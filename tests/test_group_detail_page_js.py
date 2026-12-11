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
from datetime import datetime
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
    """A group whose rows are four provider streams (dev/changelog/1893): one held through
    two accounts (the copy that joined first has Recording off) with a third account as an
    auto backup, one held twice on one account, one row with an auto backup, one alone."""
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
    fold = make_group(name='Fold feeds', in_guide=False, disabled=[ch['fox_a'].id],
                      members=[ch[k] for k in ('fox_a', 'fox_b', 'news_1', 'news_2', 'zed', 'solo')])
    duplicate_streams.recompute()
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
        db.session.commit()
        meta = {}
        for key, grp in (('sched', sched), ('stuck', stuck), ('fold', fold), ('plain', plain),
                         ('big', big)):
            path = f'/channel-groups/{grp.id}'
            page = t.client.get(path)
            assert page.status_code == 200, page.status_code
            rows = t.client.get(f'/api/channel-groups/{grp.id}/detail-rows?job_id={grp.check.id}')
            assert rows.status_code == 200, rows.status_code
            with open(os.path.join(tmp, f'{key}.html'), 'w', encoding='utf-8') as fh:
                fh.write(page.get_data(as_text=True))
            with open(os.path.join(tmp, f'{key}-rows.json'), 'w', encoding='utf-8') as fh:
                json.dump(rows.get_json(), fh)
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
        self.assertEqual(o['menu_label'], 'Remove from group')
        self.assertEqual(o['dialog']['title'], 'Remove from group')
        self.assertIn('"Alpha East" is removed from this group. It is not deleted', o['dialog']['body'])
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
        self.assertEqual(o['dialog']['title'], 'Remove from group')
        self.assertIn('2 channels are removed from this group. They are not deleted', o['dialog']['body'])
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Remove'])
        self.assertEqual(o['posts'], [{'url': self.remove_url, 'method': 'POST',
                                       'body': {'channel_ids': [self.B, self.C], 'confirm': False}}])
        self.assertEqual(o['still_selected'], [], 'a removed channel stays selected')

    def test_the_last_recording_channel_leaving_asks_and_resends_with_confirm(self):
        o = self.obs['sched']['remove_last_recording']
        self._ran_clean(o)
        self.assertEqual(o['first']['title'], 'Remove from group')
        self.assertEqual(o['second']['title'], 'Turn off the last recording member?')
        self.assertIn('The 2 selected members are the last members', o['second']['body'])
        self.assertIn('1 scheduled recording', o['second']['body'])
        bodies = [p['body'] for p in o['posts'] if p['url'] == self.remove_url]
        self.assertEqual(bodies, [{'channel_ids': [self.B, self.C], 'confirm': False},
                                  {'channel_ids': [self.B, self.C], 'confirm': True}])

    def test_a_running_recording_refuses_with_no_way_to_force_it(self):
        o = self.obs['sched']['remove_while_recording']
        self._ran_clean(o)
        self.assertEqual(o['dialog']['title'], 'This group is recording right now')
        self.assertEqual(o['dialog']['buttons'], ['Cancel', 'Open the recording'])
        bodies = [p['body'] for p in o['posts'] if p['url'] == self.remove_url]
        self.assertEqual(bodies, [{'channel_ids': [self.B], 'confirm': False}])


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class OneRowPerChannelTests(unittest.TestCase):
    """dev/changelog/1893: the Channels table has one row per provider stream. The seeded
    group (_seed_fold) holds six member rows that are four streams."""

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

    def test_one_row_per_channel_sorted_by_name_and_counted_in_channels(self):
        o = self.obs['list']
        self.assertEqual(o['names'], ['Apex Solo', 'FOX 1 HD', 'News', 'Zed TV'])
        self.assertEqual(o['sorted'], 'Channel')
        self.assertEqual(o['count'], '4')
        self.assertEqual(o['showing'], 'Showing 4 of 4')
        self.assertEqual(o['lead'], '4 channels')
        self.assertIn('2 are here through more than one row, 6 rows in all', o['count_tip'])
        self.assertNotIn('&#10;', o['count_tip'])

    def test_a_row_is_named_after_the_copy_that_joined_first_not_the_one_recording_starts_on(self):
        """The name is what the default sort reads, so it may not depend on a switch: the
        first member (Recording off) names the row, the one with Recording on fills the
        Account cell."""
        fox = self.obs['list']['fox']
        self.assertEqual(fox['href'], f"/channels/{self.ids['fox_a']}")
        self.assertEqual(fox['pill'], 'Basement')
        self.assertEqual(fox['sub'], 'also listed as "Fox One"')
        self.assertEqual(fox['row_ids'], 0, 'the copy behind the row drew a row of its own')

    def test_the_account_cell_names_one_account_and_counts_the_rest(self):
        o = self.obs['list']
        self.assertEqual(o['fox']['more'], '+2 more')
        self.assertIn('Attic (Recording off) and Cellar (auto backup)', o['fox']['more_tip'])
        self.assertEqual(o['zed']['more'], '+1 more')
        self.assertIsNone(o['solo']['more'])
        self.assertIsNone(o['news']['more'], 'a second row on one account is not another account')

    def test_a_switch_the_accounts_disagree_on_is_half_on_with_its_count(self):
        """Recording is on for one row of two, and the auto backup is in effect while a row
        is on: 2 of 3. Health check is on for both rows and counts rows only."""
        fox = self.obs['list']['fox']
        self.assertEqual(fox['rec'], {'mixed': True, 'count': '2 of 3', 'checked': False})
        self.assertEqual(fox['test'], {'mixed': False, 'checked': True})
        zed = self.obs['list']['zed']
        self.assertTrue(zed['plain'] and not zed['spart'], 'a channel with one row keeps its plain switches')
        self.assertTrue(zed['caret'], 'a row opens from its name')

    def test_only_a_second_row_on_one_account_is_a_duplicate(self):
        o = self.obs['list']
        self.assertEqual(o['news']['dup'], 'DUP \u00d72')
        self.assertEqual(o['banner'], '1 row in this group repeats a channel on an account that already has it')
        self.assertIs(o['kebab_dedup_disabled'], False)

    def test_an_opened_channel_lists_its_accounts_by_account_name(self):
        o = self.obs['opened']
        self.assertIn('One channel, on 3 accounts.', o['lede'])
        self.assertEqual([(ln['account'], ln['name'], ln['notes']) for ln in o['lines']],
                         [('Attic', 'FOX 1 HD', []), ('Basement', 'Fox One', ['used first']),
                          ('Cellar', 'Fox 1 Cellar', ['auto backup'])])
        self.assertEqual(o['lines'][0]['switches'], ['part:rec:false', 'part:test:true'])
        self.assertEqual(o['lines'][2]['switches'], ['backup:rec:true'],
                         'an auto backup has one switch, Recording, drawn on')
        self.assertIs(o['lines'][2]['menu'], False)
        self.assertEqual([ln['notes'] for ln in o['news_lines']], [['used first', 'DUP'], ['DUP']])

    def test_a_lines_menu_removes_a_copy_only_when_the_line_would_go(self):
        o = self.obs['opened']
        self.assertNotIn('Remove this copy from the group', o['line_menu'],
                         'removing a copy on another account would bring it back as an auto backup')
        self.assertIn('Remove this copy from the group', o['news_line_menu'])
        self.assertIn('Remove from group', o['row_menu'])

    def test_the_rows_switch_moves_every_row_of_the_channel_through_the_bulk_route(self):
        self.assertEqual(self.obs['row_switch']['posts'], [{
            'url': f'{self.api}/members/participation/bulk', 'method': 'POST',
            'body': {'channel_ids': [self.ids['fox_a'], self.ids['fox_b']],
                     'field': 'recording_enabled', 'enabled': True, 'confirm': False}}])

    def test_a_lines_switch_moves_that_row_alone(self):
        self.assertEqual(self.obs['line_switch']['posts'], [{
            'url': f'{self.api}/members/participation', 'method': 'POST',
            'body': {'channel_id': self.ids['fox_a'], 'field': 'recording_enabled',
                     'enabled': True, 'confirm': False}}])

    def test_turning_an_auto_backup_off_adds_its_copy_with_both_switches_off(self):
        o = self.obs['backup_off']
        self.assertEqual(o['posts'], [{
            'url': f'{self.api}/members', 'method': 'POST',
            'body': {'channel_ids': [self.ids['fox_c']], 'force': True,
                     'recording_enabled': False, 'test_enabled': False}}])
        self.assertIs(o['still_open'], True)

    def test_removing_a_channel_removes_every_row_of_it_and_says_so(self):
        o = self.obs['remove_channel']
        self.assertIn('"FOX 1 HD" is removed from this group, with every account\'s copy of it.',
                      o['dialog']['body'])
        self.assertEqual([p['body'] for p in o['posts']],
                         [{'channel_ids': [self.ids['fox_a'], self.ids['fox_b']], 'confirm': False}])

    def test_selection_is_counted_in_channels(self):
        o = self.obs['select_channel']
        self.assertEqual(o['count'], '1 channel selected')
        self.assertEqual(o['test_btn'], 'Test selected (1)')
        self.assertEqual(o['all'], '4 channels selected')
        self.assertIn('4 channels are removed from this group.', o['dialog']['body'])

    def test_the_banners_show_and_dialog_reach_only_the_repeated_rows(self):
        o = self.obs['show_duplicates']
        self.assertEqual(o['names'], ['News'])
        self.assertEqual(o['showing'], 'Showing 1 of 4')
        self.assertEqual(o['chips'], ['Copies is Twice on one account (DUP)'])
        self.assertIn('holds twice on one account', o['dedup']['body'])
        self.assertIn('Duplicate set 1 of 1', o['dedup']['body'])
        self.assertNotIn('Fox', o['dedup']['body'], 'a copy on another account was offered for removal')

    def test_a_warning_on_a_copy_behind_the_row_is_on_the_row_and_on_its_line(self):
        """The row draws the copy a recording starts on. A copy behind it that is missing
        must not be on no surface at all: its badge is on the row, and its line says which
        copy. Copies with different EPG ids each say their own."""
        o = self.changes['a_copys_warning']
        self.assertEqual(len([b for b in o['row_badges'] if 'missing' in b.lower()]), 1, o['row_badges'])
        by = {ln['account']: ln for ln in o['lines']}
        self.assertEqual(len([b for b in by['Attic']['badges'] if 'missing' in b.lower()]), 1)
        self.assertEqual(by['Basement']['badges'], [])
        self.assertIn('EPG fox.one', by['Attic']['notes'])
        self.assertIn('EPG FOX1.us', by['Basement']['notes'])

    def test_a_selected_channel_that_gains_a_row_stays_selected_whole(self):
        """The count on the bar is always the rows the bulk verbs are sent: a channel
        selected before one more copy of it joined the group is still one selected channel,
        and Remove sends all three rows."""
        o = self.changes['selection_follows_the_channel']
        self.assertEqual(o['count'], '1 channel selected')
        self.assertIs(o['box'], True)
        self.assertEqual([sorted(ids) for ids in o['removed']],
                         [sorted([self.ids['fox_a'], self.ids['fox_b'], self.ids['fox_c']])])

    def test_a_filters_counts_count_channels_and_is_not_drops_a_channel_on_that_account(self):
        o = self.filtered['account_is_not']
        self.assertEqual(dict(map(tuple, o['counts'])), {'Attic': '3', 'Basement': '2'},
                         'Attic holds four rows that are three channels')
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
        two switches, Test, Preview and Channel page. Selecting is a mode that puts a checkbox
        before each logo and shows the bulk bar."""
        o = self.phone['cards']
        self.assertNotIn('threw', o)
        self.assertEqual(o['names'], ['Apex Solo', 'FOX 1 HD', 'News', 'Zed TV'])
        self.assertEqual(o['count'], '4')
        self.assertEqual(o['sort_btn'], 'Name, A to Z')
        self.assertEqual(o['select_chip'], 'Select')
        self.assertIn('Records', o['fox']['chips'])
        self.assertTrue(o['fox']['line'], 'a phone card names its facts under the name')
        self.assertEqual(o['open_parts'], ['Recording', 'Health check'])
        self.assertEqual(o['open_acts'], ['Test', 'Preview', 'Channel page'])
        self.assertEqual([c['account'] for c in o['copies']], ['Attic', 'Basement', 'Cellar'])
        self.assertEqual(o['picks'], 4)
        self.assertIs(o['bulk_shown'], True)

    def test_a_quick_chip_filters_the_list_it_counts(self):
        """The list bar's quick chips (design/standard.md 4.12, dev/changelog/1968) narrow the
        list to what their count says: a chip lit over an unchanged list says a filter is on
        when none is."""
        o = self.phone['quick']
        self.assertNotIn('threw', o)
        counts = {c.rsplit(' ', 1)[0]: int(c.rsplit(' ', 1)[1]) for c in o['chips']}
        self.assertEqual(len(o['unchecked']), counts['Not checked'])
        self.assertTrue(o['active'].startswith('Not checked'))
        self.assertEqual(len(o['rec']), counts['Recording on'])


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
            'Guide listings from', 'Warn about mismatched EPG data', 'Warn about mixed video formats',
            'Warn when no member matches the group format', 'Warn about members no health check covers',
            'Delete this group on a date'])
        self.assertEqual(o['note_after'], 'All related settings.')
        self.assertEqual(o['tags'], ['Test profile', 'Guide listings from', 'Warn about mismatched EPG data',
                                     'Warn about mixed video formats',
                                     'Warn when no member matches the group format',
                                     'Warn about members no health check covers',
                                     'Delete this group on a date', 'Delete on'])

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
