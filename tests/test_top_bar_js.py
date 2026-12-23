"""Tier 0 - the shell's top bar in a real DOM (static/js/nav-alerts.js and base.html's sidebar
scripts; design/standard.md §4.16, §5; dev/changelog/1964).

Python cannot reach any of this: the server renders the bell's count and both chips hidden,
which is also exactly what the page looks like if the script threw on line one.
tests/support/top_bar.mjs loads a page the real app rendered, evaluates the shipped scripts
into it, feeds them /api/nav-status payloads and clicks, and reports. Every assertion lives
here. The server's half of the bell is tests/test_bell_alerts.py; the chips' rows'
destinations are tests/test_activity_chip_links.py.

What it cannot cover: jsdom computes no layout, so where a list sits under its chip, the
phone's sheet, and the scroll lock (which reads layout) are browser work.

  python3 -m unittest tests.test_top_bar_js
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

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'top_bar.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    """Render one real page, drive the scripts over it once in node, and return every
    scenario's observations."""
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    try:
        html = t.app.test_client().get('/').get_data(as_text=True)
    finally:
        t.cleanup()
    with tempfile.TemporaryDirectory() as tmp:
        page = os.path.join(tmp, 'page.html')
        with open(page, 'w', encoding='utf-8') as fh:
            fh.write(html)
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO, page],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr}')
    _RESULT = json.loads(proc.stdout)
    return _RESULT


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class _Base(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()


class BootTests(_Base):
    def test_no_script_error(self):
        self.assertEqual(self.obs['errors'], [])


class BellCountTests(_Base):
    def test_errors_and_warnings_count_in_both_bars_red_while_any_is_an_error(self):
        self.assertEqual(len(self.obs['bellCounts']), 2, 'the desktop bar and the phone bar each carry one')
        for b in self.obs['bellCounts']:
            self.assertEqual((b['shown'], b['text'], b['cls']), (True, '3', 'bell-n bell-bad'))
            self.assertEqual(b['label'], 'Alerts: 1 error, 2 warnings unread')

    def test_warnings_alone_are_amber(self):
        for b in self.obs['bellWarnOnly']:
            self.assertEqual((b['shown'], b['text'], b['cls']), (True, '2', 'bell-n bell-warn'))

    def test_info_alone_shows_no_number(self):
        for b in self.obs['bellNone']:
            self.assertFalse(b['shown'])
            self.assertEqual(b['label'], 'Alerts')

    def test_a_counts_only_call_moves_the_number_and_drops_the_list(self):
        """The boot block at first paint and the Alerts page after a click carry the counts
        alone. A list kept from before could name an alert just marked read, and an empty
        one would say "Nothing to read" beside a count, so the bell says it is reading until
        the next poll (the review of dev/changelog/1964)."""
        c = self.obs['countsOnly']
        self.assertEqual([b['text'] for b in c['bells']], ['1', '1'])
        self.assertEqual((c['rows'], c['xs']), (0, 0))
        self.assertTrue(c['waiting'])
        self.assertFalse(c['nothingToRead'])


class BellListTests(_Base):
    def test_the_bell_opens_its_list_in_place_and_does_not_navigate(self):
        """A tap is all a phone has, so a chip that navigated could never be read there
        (dev/changelog/949)."""
        o = self.obs['bellOpen']
        self.assertFalse(o['prevented'])
        self.assertTrue(o['pop']['open'])
        self.assertEqual(o['pop']['cls'], 'pop-panel pop-bell')
        self.assertTrue(o['chipOn'])
        self.assertEqual(o['expanded'], 'true')

    def test_each_row_opens_what_it_is_about(self):
        rows = self.obs['bellOpen']['pop']['rows']
        self.assertEqual([r['href'] for r in rows],
                         ['/accounts/2', '/alerts?open=4#alert-4', '/maintenance',
                          '/alerts?open=6#alert-6'])
        # No words naming where it goes under a row, and severity in words (dev/changelog/2135).
        self.assertNotIn('Account', rows[0]['text'])
        self.assertIn('Error', rows[0]['text'])
        self.assertEqual(self.obs['bellOpen']['pop']['menuLinks'][1],
                         ['Show details', '/alerts?open=4#alert-4'])

    def test_each_row_has_its_own_mark_read_and_the_list_has_mark_all_read(self):
        o = self.obs['bellOpen']['pop']
        self.assertEqual(o['xs'], ['9', '4', '5', '6'])
        self.assertTrue(o['readAll'])
        self.assertEqual(o['foot'], ['/alerts'])

    def test_a_title_is_text_never_markup(self):
        """Alert titles carry provider and path text."""
        o = self.obs['bellOpen']
        self.assertEqual(o['pop']['imgs'], 0)
        self.assertFalse(o['xss'])
        self.assertIn('<img src=x', o['pop']['rows'][0]['text'])

    def test_a_poll_redraws_the_list_only_when_it_changed(self):
        """Its rows are links: rewriting them under the pointer on every poll would lose
        the click."""
        self.assertTrue(self.obs['samePollKeepsRows'])
        self.assertEqual(self.obs['changedPollRedraws'], {'same': False, 'rows': 3})

    def test_the_x_takes_the_row_off_at_once_posts_and_refreshes(self):
        m = self.obs['markRead']
        self.assertTrue(m['goneAtOnce'])
        self.assertEqual(m['calls'], [['POST', '/api/alerts/4/read']])
        self.assertEqual(m['refreshes'], 1)
        self.assertTrue(m['stillOpen'])

    def test_a_failed_mark_read_says_so_and_refreshes(self):
        self.assertEqual(self.obs['markReadFailed'], {'toast': True, 'refreshes': 1})

    def test_mark_all_read_posts_once_and_closes_the_list(self):
        self.assertEqual(self.obs['readAll'],
                         {'calls': [['POST', '/api/alerts/read_all']], 'closed': True})


class OpenCloseTests(_Base):
    def test_the_same_chip_again_closes_it(self):
        self.assertEqual(self.obs['secondClickCloses'], {'closed': True, 'on': False})

    def test_escape_closes_it_and_hands_focus_back_to_the_chip(self):
        self.assertEqual(self.obs['escapeCloses'], {'closed': True, 'focused': True})

    def test_a_click_outside_closes_it(self):
        self.assertTrue(self.obs['outsideCloses'])

    def test_opened_from_the_keyboard_the_list_takes_focus(self):
        """The list sits apart from its chip in the document, so Tab from the chip would
        walk past it."""
        self.assertTrue(self.obs['keyboardFocus'])


class RecordingsChipTests(_Base):
    def test_nothing_recording_hides_the_chip_even_with_recordings_scheduled(self):
        """The chips are for what is happening now (dev/changelog/1964); the
        server's dim state is hidden here."""
        for c in self.obs['recOnlyScheduled']['rec'] + self.obs['recOnlyScheduled']['job']:
            self.assertFalse(c['shown'])

    def test_recording_shows_the_count_and_its_word_in_both_bars(self):
        for c in self.obs['recActive']:
            self.assertEqual((c['shown'], c['n'], c['word']), (True, '2', ' recordings'))

    def test_the_list_bands_recording_now_and_scheduled_apart(self):
        o = self.obs['recOpen']
        self.assertEqual(o['bands'], ['Recording now2', 'Scheduled6'])
        self.assertEqual([r['href'] for r in o['rows']],
                         ['/recordings/10', '/recordings/11', '/recordings/20', '/recordings/21',
                          '/recordings/22', '/recordings/23'])
        self.assertIn('NBC · ends 9:30 PM (in 40m)', o['rows'][0]['text'])
        self.assertIn('FS1 · starts Fri 8:00 PM (in 2d)', o['rows'][2]['text'])
        self.assertEqual(o['foot'], ['/recordings'])

    def test_a_name_is_text_never_markup(self):
        self.assertIn('Game 0 <b>', self.obs['recOpen']['rows'][0]['text'])

    def test_the_list_closes_when_the_last_recording_ends(self):
        self.assertTrue(self.obs['recEndedClosesList'])


class JobsChipTests(_Base):
    def test_running_and_queued_count_together(self):
        for c in self.obs['jobs']:
            self.assertEqual((c['shown'], c['n'], c['word']), (True, '3', ' jobs'))
        for c in self.obs['oneJob']:
            self.assertEqual(c['word'], ' job')

    def test_queued_rows_say_so_and_every_row_opens_what_it_works_on(self):
        o = self.obs['jobsOpen']
        self.assertEqual([r['href'] for r in o['rows']],
                         ['/channel-groups/3', '/channel-groups/7', '/channel-groups/7'])
        self.assertEqual(o['queuedChips'], ['Queued', 'Queued'])
        self.assertEqual(o['foot'], ['/jobs'])


class StatsChipTests(_Base):
    def test_the_chip_shows_cpu_and_turns_amber_then_red(self):
        self.assertEqual(self.obs['statsBad'][0]['cpu'], '88')
        self.assertIn('v-bad', self.obs['statsBad'][0]['cls'])
        self.assertIn('v-warn', self.obs['statsWarn'][0]['cls'])

    def test_its_list_names_each_reading(self):
        rows = self.obs['statsOpen']['stats']
        self.assertEqual([r.split(' ')[0][:3] for r in rows], ['CPU', 'Mem', 'Dis', 'Ver'])
        self.assertIn('1.2 TB free', rows[2])

    def test_a_phone_has_no_box_numbers(self):
        """On a phone they move to the System page (design/standard.md §5.3); until it is
        built they are not shown there (dev/changelog/1964)."""
        self.assertEqual(self.obs['phoneHasNoStats'], 0)


class WideModeTests(_Base):
    def test_the_switch_flips_the_page_and_keeps_the_choice(self):
        on = self.obs['wideOn']
        self.assertTrue(on['html'])
        self.assertEqual(on['pressed'], 'true')
        self.assertEqual(on['calls'], [['POST', '/api/user-prefs/wide_mode', '{"value":true}']])
        self.assertEqual(self.obs['wideOff'], {'html': False, 'pressed': 'false'})


class SidebarTests(_Base):
    def test_a_folded_system_carries_readiness_counts(self):
        self.assertEqual(self.obs['foldedSystemCarriesCounts'], ['2', '1'])

    def test_opening_a_fold_drops_the_copies_and_saves_nothing(self):
        """Nothing remembers a fold (dev/changelog/1372)."""
        o = self.obs['openedSystem']
        self.assertEqual((o['folded'], o['expanded'], o['sum']), (False, 'true', 0))
        self.assertEqual(o['calls'], 2, 'only the two wide-mode saves before it')

    def test_the_folded_sidebars_tip_names_each_count(self):
        self.assertEqual(self.obs['railTip'], 'Readiness (2 blocked things, 1 degraded thing)')

    def test_the_folded_sidebars_tip_opens_beside_its_icon(self):
        """Above the icon, the tip covered the icons over it (the browser check of
        dev/changelog/1964). Unfolded, the link carries no tip at all."""
        self.assertEqual(self.obs['railTipSide'], 'right')
        self.assertIsNone(self.obs['railTipSideUnfolded'])


class MoreSheetTests(_Base):
    def test_it_is_not_in_the_document_until_opened(self):
        """A second copy of the menu in the document would be found by every
        querySelector('.modal') and every scan of the page's links."""
        self.assertEqual(self.obs['moreAbsentUntilOpened'], 0)

    def test_it_lists_every_link_flat_with_the_sidebars_live_counts(self):
        o = self.obs['moreOpen']
        self.assertEqual(o['count'], 1)
        self.assertEqual(o['folds'], 0)
        self.assertEqual(o['links'], [
            '/get-started', '/', '/guide', '/channels', '/recordings',
            '/channel-groups', '/channel-collections', '/channels/hide-rules', '/tags', '/epg-manager',
            '/iptv-output', '/sports',
            '/accounts', '/rules', '/profiles', '/health-check-profiles', '/ai-mcp',
            '/channels/health-checks', '/alerts', '/readiness', '/jobs', '/logs', '/maintenance', '/settings'])
        self.assertEqual(o['readyBad'], {'text': '2', 'shown': True})

    def test_escape_closes_it(self):
        self.assertEqual(self.obs['moreEscape'], {'count': 0})



class WatchingChipTests(_Base):
    """The IPTV output's chip (dev/changelog/2019): counted from the nav poll, its list asked for
    only while it is open."""

    def test_nobody_watching_hides_the_chip(self):
        self.assertEqual([c['shown'] for c in self.obs['watchNone']], [False, False])

    def test_it_shows_the_count_and_watching_in_both_bars(self):
        self.assertEqual(len(self.obs['watchOne']), 2, 'the desktop bar and the phone bar each carry one')
        for one, three in zip(self.obs['watchOne'], self.obs['watchThree']):
            self.assertEqual((one['shown'], one['n'], one['word']), (True, '1', ' watching'))
            self.assertEqual((three['shown'], three['n'], three['word']), (True, '3', ' watching'))

    def test_the_poll_never_reads_the_list(self):
        self.assertEqual(self.obs['watchNoReadBeforeOpen'], 0)

    def test_opening_reads_the_list_once_and_says_it_is_reading(self):
        self.assertEqual(self.obs['watchReading'], {'open': True, 'reading': True, 'calls': 1})

    def test_the_list_is_the_servers_rows_with_their_links(self):
        o = self.obs['watchOpen']
        self.assertEqual(o['cls'], 'pop-panel pop-watch')
        self.assertEqual([r['href'] for r in o['rows']],
                         ['/channels/1', '/channels/2', '/accounts/3'] * 2)
        self.assertEqual(o['head'], 'Watching now 2')
        self.assertEqual(o['footText'], '2 plays through ChannelBin')
        self.assertEqual(o['foot'], ['/iptv-output'])

    def test_a_poll_reads_it_again_only_when_the_plays_changed(self):
        self.assertEqual(self.obs['watchSamePoll'], 0)
        self.assertEqual(self.obs['watchChangedPoll'],
                         {'calls': 1, 'rows': ['/channels/1', '/channels/2', '/accounts/3']})

    def test_opened_again_on_the_same_plays_it_reads_nothing(self):
        self.assertEqual(self.obs['watchReopen'], {'calls': 0, 'rows': 3})

    def test_a_failed_read_says_so(self):
        self.assertTrue(self.obs['watchFailed'])

    def test_the_last_play_ending_closes_the_list_and_hides_the_chip(self):
        self.assertTrue(self.obs['watchEnded']['closed'])
        self.assertEqual([c['shown'] for c in self.obs['watchEnded']['chips']], [False, False])

    def test_a_failed_read_while_open_drops_the_old_rows_and_says_so(self):
        self.assertEqual(self.obs['watchFailedOpen'], {'error': True, 'rows': 0, 'head': 'Watching now 2'})


if __name__ == '__main__':
    unittest.main()
