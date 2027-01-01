"""Tier 0 - the Settings page's Basic/Advanced view, search and changed filter in a real DOM.

The view, the query and the changed-from-default chip are three inputs to one filter
function in static/js/settings.js (DESIGN.md 15.9, dev/changelog/1005 and 1006), which also
dims a row whose gate is off from the gating controls' live values (1007). The server
renders every row either way, so what Basic hides, what a filter in Basic brings back,
how it says so, and what gets saved are all browser behavior - none of it is visible from a
response body.

tests/support/settings_page.mjs runs the shipped util.js and settings.js against the page
the Flask app really answered with the view pref unset and with it saved as Advanced, and
reports; every assertion lives here.

What it cannot cover: jsdom computes no layout, so where the switch sits at 375px, and
whether switching view keeps the section being read in place, are browser work.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_settings_page_js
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
from tests.support.settings_page import (  # noqa: E402
    BASIC_SETTINGS, PREF_SETTINGS, card_paths, declared_setting_paths, page_cards,
)
from app.routes.settings import SETTINGS_VIEW_PREF  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'settings_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

# The cards with no Basic field (DESIGN.md 15.9). System is not here: its LAN-exposure
# warning has no tier and shows whenever the bind address is open.
EMPTY_IN_BASIC = ('watchdog', 'http', 'logging', 'backups', 'debug')

ALL_SETTINGS = declared_setting_paths()
# What the page's totals count: every config.yaml row and the two kept for the person.
SETTING_TOTAL = len(ALL_SETTINGS) + len(PREF_SETTINGS)

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    # A config that sets nothing, so the changed-from-default chip counts only the three
    # saves below - the test app's temp paths are settings rows too (dev/changelog/1130).
    t.sandbox_config({}, keep_sandbox_paths=False)
    tmp = tempfile.mkdtemp(prefix='settings_page_js_')
    try:
        t.app.config['WTF_CSRF_ENABLED'] = False
        client = t.app.test_client()

        def snapshot(name):
            resp = client.get('/settings')
            if resp.status_code != 200:
                raise AssertionError(f'/settings answered {resp.status_code} for {name}')
            html = resp.get_data(as_text=True)
            with open(os.path.join(tmp, f'{name}.html'), 'w', encoding='utf-8') as f:
                f.write(html)
            return html

        cards = page_cards(snapshot('plain'))
        # One Basic field (Recording) and two Advanced ones (Watchdog, Sync), saved the way
        # the page saves them.
        for path, value in (('recording.retention_days', 30),
                            ('watchdog.poll_interval_seconds', 9),
                            ('sync.epg_collapse_threshold_percent', 35)):
            r = client.post('/api/settings/field', json={'path': path, 'value': value})
            if not (r.get_json() or {}).get('changed_from_default'):
                raise AssertionError(f'saving {path} did not report a change: {r.get_data(as_text=True)}')
        snapshot('basic')
        client.post(f'/api/user-prefs/{SETTINGS_VIEW_PREF}', json={'value': True})
        snapshot('advanced')

        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}')
        _RESULT = {**json.loads(proc.stdout), '_cards': cards}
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
        cls.obs = _observe()[cls.SCENARIO]
        cls.cards = _observe()['_cards']
        if 'error' in cls.obs:
            raise AssertionError(f'{cls.SCENARIO} threw in the page:\n{cls.obs["error"]}')

    def test_the_page_ran_without_errors(self):
        self.assertEqual(self.obs['errors'], [])


class NeverChosenOpensInBasicTests(_Base, unittest.TestCase):
    SCENARIO = 'basic_boot'

    def test_only_the_basic_fields_show(self):
        self.assertEqual(self.obs['view'], 'basic')
        self.assertCountEqual(self.obs['shownPaths'], BASIC_SETTINGS)
        self.assertEqual(self.obs['checked'], ['basic'])
        self.assertEqual(self.obs['on'], ['basic'])

    def test_the_script_takes_over_from_the_first_paint_rule(self):
        self.assertTrue(self.obs['ready'])

    def test_opening_the_page_saves_nothing(self):
        self.assertEqual(self.obs['posts'], [])

    def test_a_card_with_nothing_basic_keeps_its_head_and_foot_and_dims_on_the_rail(self):
        """Mockup 106 (dev/changelog/2138): with no filter on, every section stays; one
        with nothing Basic is its head, "0 of N", and its foot saying what Advanced holds."""
        for sec in EMPTY_IN_BASIC:
            with self.subTest(sec=sec):
                n = len(card_paths(self.cards, sec))
                s = self.obs['sections'][sec]
                self.assertFalse(s['collapsed'])
                self.assertEqual(s['head'], f'0 of {n}')
                self.assertEqual(s['more'], f"{n} more setting{'' if n == 1 else 's'} in Advanced Show Advanced")
                self.assertTrue(s['railDim'])
                self.assertEqual(s['rail'], '0')

    def test_a_split_card_says_how_many_more_are_in_advanced(self):
        rec = self.obs['sections']['recording']
        self.assertFalse(rec['collapsed'])
        rows = card_paths(self.cards, 'recording')
        basic = BASIC_SETTINGS.intersection(rows)
        self.assertEqual(rec['rail'], str(len(basic)))
        self.assertEqual(rec['head'], f'{len(basic)} of {len(rows)}')
        self.assertEqual(rec['more'], f'{len(rows) - len(basic)} more settings in Advanced Show Advanced')
        rows = card_paths(self.cards, 'integrations')
        self.assertEqual(self.obs['sections']['integrations']['more'],
                         f'{len(rows) - len(BASIC_SETTINGS.intersection(rows))} more settings in Advanced '
                         'Show Advanced')

    def test_each_band_counts_its_basic_rows_of_all(self):
        """design/standard.md 4.14: a band says "1 of 2" in Basic."""
        bands = dict(self.obs['sections']['recording']['bands'])
        groups = {h: paths for _, h, paths in self.cards['recording']}
        for name, count in bands.items():
            with self.subTest(band=name):
                paths = groups[name]
                self.assertEqual(count, f'{len(BASIC_SETTINGS.intersection(paths))} of {len(paths)}')

    def test_a_group_with_nothing_basic_hides_its_heading(self):
        self.assertEqual(self.obs['sections']['recording']['hiddenGroups'],
                         ['full-account', 'conversion-resilience', 'collision-avoidance',
                          'measurement'])

    def test_the_basic_forms_stay(self):
        self.assertEqual(self.obs['sections']['security']['hiddenUnits'], 0)
        self.assertEqual(self.obs['sections']['integrations']['hiddenUnits'], 0)

    def test_the_search_box_counts_every_setting_because_search_reaches_all_of_them(self):
        self.assertEqual(self.obs['placeholder'],
                         f'Search {SETTING_TOTAL} settings by name, description or key')


class SearchInBasicTests(_Base, unittest.TestCase):
    SCENARIO = 'basic_search'

    def test_a_match_outside_basic_is_shown_and_marked(self):
        during = self.obs['during']
        self.assertIn('watchdog.stall_timeout_seconds', during['shownAdvancedHits'])
        self.assertEqual(len(during['shownAdvancedHits']), 11)
        self.assertFalse(during['sections']['watchdog']['collapsed'])

    def test_the_page_says_the_matches_are_advanced_and_offers_the_switch(self):
        during = self.obs['during']
        self.assertEqual(
            during['notice'],
            '11 matches are Advanced settings. They are marked Advanced and show only while '
            'you search. Show Advanced')
        self.assertEqual(during['noticeAction'], 'Show Advanced')

    def test_counts_are_matches_and_spelled_right(self):
        during = self.obs['during']
        self.assertEqual(during['chip'], f'11 of {SETTING_TOTAL} settings')
        self.assertEqual(during['sections']['watchdog']['head'], '5 matches')
        self.assertIsNone(during['sections']['recording']['more'])

    def test_clearing_the_search_goes_back_to_basic_and_saves_nothing(self):
        cleared = self.obs['cleared']
        self.assertCountEqual(cleared['shownPaths'], BASIC_SETTINGS)
        self.assertIsNone(cleared['notice'])
        self.assertEqual(self.obs['posts'], [])


class NoticeSwitchTests(_Base, unittest.TestCase):
    SCENARIO = 'notice_switch'

    def test_show_advanced_saves_the_choice_and_keeps_what_was_found(self):
        self.assertEqual(self.obs['after']['view'], 'advanced')
        self.assertIsNone(self.obs['after']['notice'])
        self.assertEqual(self.obs['posts'],
                         [{'path': f'/api/user-prefs/{SETTINGS_VIEW_PREF}', 'body': {'value': True}}])
        self.assertCountEqual(self.obs['cleared']['shownPaths'], ALL_SETTINGS)


class FooterSwitchTests(_Base, unittest.TestCase):
    SCENARIO = 'footer_switch'

    def test_a_card_footer_switches_the_whole_page_and_saves_it(self):
        self.assertEqual(self.obs['view'], 'advanced')
        self.assertCountEqual(self.obs['shownPaths'], ALL_SETTINGS)
        self.assertEqual(self.obs['posts'],
                         [{'path': f'/api/user-prefs/{SETTINGS_VIEW_PREF}', 'body': {'value': True}}])


class SavedAdvancedTests(_Base, unittest.TestCase):
    SCENARIO = 'advanced_boot'

    def test_a_saved_advanced_choice_opens_in_advanced(self):
        opened = self.obs['opened']
        self.assertEqual(opened['view'], 'advanced')
        self.assertEqual(opened['checked'], ['advanced'])
        self.assertCountEqual(opened['shownPaths'], ALL_SETTINGS)
        self.assertFalse(any(s['collapsed'] for s in opened['sections'].values()))
        self.assertFalse(any(s['more'] for s in opened['sections'].values()))
        n = len(card_paths(self.cards, 'watchdog'))
        self.assertEqual(opened['sections']['watchdog']['head'], f'{n} settings')
        self.assertIn(['Stall detection', '4 settings'], opened['sections']['watchdog']['bands'])

    def test_switching_back_saves_basic_once(self):
        self.assertCountEqual(self.obs['switched']['shownPaths'], BASIC_SETTINGS)
        self.assertEqual(self.obs['posts'],
                         [{'path': f'/api/user-prefs/{SETTINGS_VIEW_PREF}', 'body': {'value': False}}])


class SurfaceSearchTests(_Base, unittest.TestCase):
    SCENARIO = 'surface_search'

    def test_a_page_that_answers_the_search_is_a_slim_card_above_the_sections(self):
        """Mockup 106: an answer that is not a row (design/standard.md 4.32)."""
        self.assertEqual(self.obs['surfaces'], ['Backup and restore'])
        self.assertIn(' + 1 page', self.obs['chip'])


class DeepLinkTests(_Base, unittest.TestCase):
    SCENARIO = 'deep_link'

    def test_a_link_to_an_advanced_setting_lands_on_it_in_basic(self):
        self.assertEqual(self.obs['shownPaths'], ['watchdog.early_fail_abort_count'])
        self.assertEqual(self.obs['view'], 'basic')
        self.assertTrue(self.obs['notice'].startswith('1 match is an Advanced setting.'))


CHANGED = ['recording.retention_days', 'watchdog.poll_interval_seconds',
           'sync.epg_collapse_threshold_percent']


class ChangedChipTests(_Base, unittest.TestCase):
    SCENARIO = 'changed_chip'

    def test_the_marks_come_from_the_server_and_the_chip_counts_them(self):
        before = self.obs['before']
        self.assertEqual(before['changedPaths'], CHANGED)
        self.assertEqual(before['changedChip'],
                         {'active': False, 'pressed': 'false', 'disabled': False, 'count': '3'})

    def test_the_chip_shows_only_changed_rows_across_tiers(self):
        on = self.obs['on']
        self.assertEqual(on['shownPaths'], CHANGED)
        self.assertEqual(on['shownAdvancedHits'], CHANGED[1:])
        self.assertEqual(on['changedChip']['active'], True)
        self.assertEqual(on['changedChip']['pressed'], 'true')
        self.assertEqual(on['view'], 'basic')

    def test_the_counts_say_changed(self):
        on = self.obs['on']
        self.assertEqual(on['chip'], f'3 of {SETTING_TOTAL} settings')
        self.assertEqual(on['sections']['recording']['head'], '1 changed')
        self.assertEqual(on['sections']['watchdog']['head'], '1 changed')
        self.assertFalse(on['sections']['watchdog']['collapsed'])
        self.assertEqual(on['sections']['display']['head'], 'none changed')
        self.assertTrue(on['sections']['display']['collapsed'])
        self.assertEqual(on['sections']['watchdog']['rail'], '1')
        self.assertIsNone(on['sections']['recording']['more'])

    def test_the_notice_names_the_filter_not_the_search(self):
        self.assertEqual(
            self.obs['on']['notice'],
            '2 changed settings are Advanced. They are marked Advanced and show only while '
            'Changed from default is on. Show Advanced')

    def test_the_forms_hide_while_it_is_on(self):
        self.assertEqual(self.obs['on']['sections']['security']['hiddenUnits'], 1)
        self.assertEqual(self.obs['on']['sections']['integrations']['hiddenUnits'], 1)

    def test_the_address_bar_carries_it_for_a_reload(self):
        self.assertEqual(self.obs['on']['url'], '?changed=1')
        self.assertEqual(self.obs['off']['url'], '')

    def test_a_search_narrows_within_it(self):
        self.assertEqual(self.obs['withSearch']['shownPaths'], ['watchdog.poll_interval_seconds'])
        self.assertEqual(self.obs['withSearch']['sections']['watchdog']['head'], '1 match')

    def test_turning_it_off_goes_back_to_basic_and_saves_nothing(self):
        off = self.obs['off']
        self.assertCountEqual(off['shownPaths'], BASIC_SETTINGS)
        self.assertIsNone(off['notice'])
        self.assertEqual(off['changedChip']['active'], False)
        self.assertEqual(self.obs['posts'], [])


class ChangedSaveTests(_Base, unittest.TestCase):
    SCENARIO = 'changed_save'

    def test_a_save_back_to_the_default_clears_the_mark_and_the_row_leaves_the_list(self):
        self.assertEqual(self.obs['posts'], [{'path': '/api/settings/field',
                                              'body': {'path': 'recording.retention_days', 'value': 0}}])
        self.assertEqual(self.obs['changedPaths'], CHANGED[1:])
        self.assertEqual(self.obs['shownPaths'], CHANGED[1:])
        self.assertEqual(self.obs['changedChip']['count'], '2')


class ChangedReloadTests(_Base, unittest.TestCase):
    SCENARIO = 'changed_reload'

    def test_a_reload_with_changed_1_lands_on_the_same_list(self):
        self.assertEqual(self.obs['shownPaths'], CHANGED)
        self.assertTrue(self.obs['changedChip']['active'])


class NothingChangedTests(_Base, unittest.TestCase):
    SCENARIO = 'changed_none'

    def test_the_chip_stays_and_says_zero(self):
        self.assertEqual(self.obs['opened']['changedPaths'], [])
        self.assertEqual(self.obs['opened']['changedChip'],
                         {'active': False, 'pressed': 'false', 'disabled': True, 'count': '0'})

    def test_a_disabled_chip_does_nothing(self):
        self.assertCountEqual(self.obs['clicked']['shownPaths'], BASIC_SETTINGS)
        self.assertIsNone(self.obs['clicked']['verdict'] or None)


class NothingChangedReloadTests(_Base, unittest.TestCase):
    SCENARIO = 'changed_none_reload'

    def test_the_page_says_nothing_is_changed_and_the_chip_can_still_turn_off(self):
        opened = self.obs['opened']
        self.assertEqual(opened['verdict'],
                         'No setting in config.yaml is changed from its default. Show all settings')
        self.assertEqual(opened['changedChip']['disabled'], False)
        self.assertCountEqual(self.obs['cleared']['shownPaths'], BASIC_SETTINGS)
        self.assertIsNone(self.obs['cleared']['verdict'] or None)


PP = 'recording.post_process'
PP_OFF = 'Not used while Post-process (remux) is off'
SW = 'Video encoder is Software'
# The GPU rows read nothing while the encoder is software (dev/changelog/1125, 1184); the
# HEVC quality row also waits on the codec.
GPU_ROWS = (f'{PP}.video_codec', f'{PP}.vaapi_device', f'{PP}.vaapi_qp', f'{PP}.vaapi_decode')
HEVC_QP = f'{PP}.vaapi_hevc_qp'
HEVC_OFF = 'Video codec is H.264'


def _gpu_gated(prefix):
    """The GPU rows' badges when `prefix` (a gate line, or '' for none) is also unmet."""
    lead = f'{prefix} and ' if prefix else 'Not used while '
    out = {row: f'{lead}{SW}' for row in GPU_ROWS}
    if prefix:
        # Three unmet gates read "A, B and C".
        out[HEVC_QP] = f'{prefix}, {SW} and {HEVC_OFF}'
    else:
        out[HEVC_QP] = f'Not used while {SW} and {HEVC_OFF}'
    return out


def _feed_gated():
    """The output feed's rows on first paint: the feed is off, so every one of its gated
    rows names that; the held seats also name the mode, which rests on proxy."""
    off = 'Not used while IPTV output is off'
    of = 'integrations.output_feed'
    out = {f'{of}.{leaf}': off for leaf in ('mode', 'accounts', 'reserve_seconds', 'buffer_mb',
                                             'max_viewers', 'idle_seconds',
                                             'max_session_hours', 'xmltv_days',
                                             'sports_before_minutes', 'sports_after_minutes',
                                             'sports_logos', 'up_next_results', 'rewind', 'find_commercials')}
    for leaf in ('rewind_minutes', 'rewind_dir'):
        out[f'{of}.{leaf}'] = f'{off} and ChannelBin TV: pause and rewind live TV is off'
    out[f'{of}.mute_commercials'] = f'{off} and ChannelBin TV: look for commercials (beta) is off'
    out[f'{of}.held_seats'] = f'{off} and How the IPTV player gets the stream is Proxy'
    return out


class GatedRowTests(_Base, unittest.TestCase):
    """A field nothing reads while a switch or mode elsewhere on the page says so fades and
    shows a badge naming that gate, and follows the control live (DESIGN.md 15.9, dev/changelog/1007)."""
    SCENARIO = 'gates'

    def test_the_first_paint_follows_the_values_on_the_page(self):
        # _DEFAULTS: move on complete, the post-script and the login gate are off; post-process
        # is on, mp4, re-encode when damaged, auto-restart on, collisions paused.
        self.assertEqual(self.obs['opened']['gated'], {
            **_gpu_gated(''),
            'recording.move_on_complete.destination': 'Not used while Move on complete is off',
            'recording.post_script.path': 'Not used while Run post-completion script is off',
            'auth.session_timeout_minutes': 'Not used while Require a password is off',
            **_feed_gated(),
        })
        self.assertTrue(self.obs['opened']['emptyLinesWhenUngated'])

    def test_turning_post_process_off_dims_all_twenty_one_of_its_rows_before_the_save_answers(self):
        gated = self.obs['ppOff']['gated']
        pp_rows = {k: v for k, v in gated.items() if k.startswith(PP)}
        self.assertEqual(len(pp_rows), 21)
        gpu = _gpu_gated(PP_OFF)
        self.assertEqual({v for k, v in pp_rows.items() if k not in gpu}, {PP_OFF})
        # The GPU rows carry the post-process gate AND their own encoder gate.
        self.assertEqual({k: v for k, v in pp_rows.items() if k in gpu}, gpu)

    def test_turning_it_back_on_undims_them(self):
        self.assertEqual(self.obs['ppOn']['gated'], self.obs['opened']['gated'])
        self.assertTrue(self.obs['ppOn']['emptyLinesWhenUngated'])

    def test_mkv_dims_the_encode_settings_and_nothing_else(self):
        pp_rows = {k: v for k, v in self.obs['mkv']['gated'].items() if k.startswith(PP)}
        line = 'Not used while Output format is MKV'
        self.assertEqual(pp_rows, {f'{PP}.reencode_mode': line, f'{PP}.video_crf': line,
                                   f'{PP}.max_height': line,
                                   f'{PP}.audio_bitrate_kbps': line,
                                   f'{PP}.audio_channels': line,
                                   f'{PP}.loudness_normalize': line,
                                   f'{PP}.video_encoder': line,
                                   **_gpu_gated(line)})

    def test_every_unmet_gate_is_named(self):
        self.assertEqual(self.obs['mkvNever']['gated'][f'{PP}.video_crf'],
                         'Not used while Output format is MKV and '
                         'Video re-encode (MP4 seek repair) is Never')

    def test_never_dims_only_the_encoder_rows(self):
        pp_rows = {k: v for k, v in self.obs['never']['gated'].items() if k.startswith(PP)}
        line = 'Not used while Video re-encode (MP4 seek repair) is Never'
        self.assertEqual(pp_rows, {f'{PP}.video_crf': line, f'{PP}.video_encoder': line,
                                   f'{PP}.max_height': line, **_gpu_gated(line)})

    def test_a_gated_row_that_matches_a_search_is_still_a_hit(self):
        self.assertEqual(self.obs['searched']['gatedHits'],
                         [f'{PP}.video_crf', f'{PP}.vaapi_qp'])
        self.assertIn(f'{PP}.video_crf', self.obs['searched']['shownPaths'])

    def test_the_restart_budget_and_the_speed_assumption_follow_their_own_switches(self):
        pp_rows = {k: v for k, v in self.obs['restartAndCollision']['gated'].items()
                   if k.startswith(PP)}
        self.assertEqual(pp_rows, {
            **_gpu_gated(''),
            f'{PP}.max_restart_attempts': 'Not used while Auto-restart stopped conversions is off',
            f'{PP}.collision_lookahead_multiplier':
                'Not used while When a conversion collides with a recording is Off',
        })

    def test_move_on_complete_undims_its_destination(self):
        self.assertNotIn('recording.move_on_complete.destination', self.obs['moveOn']['gated'])



class RailNoMatchTests(_Base, unittest.TestCase):
    """dev/changelog/2139: a search that matched nothing left one rail entry lit, and the
    phone's Section bar naming it, though no section was on screen."""
    SCENARIO = 'rail_no_match'

    def test_one_section_is_lit_before_the_search(self):
        self.assertEqual(len(self.obs['before']['here']), 1)

    def test_nothing_is_lit_when_nothing_matches(self):
        self.assertEqual(self.obs['none']['here'], [])
        self.assertEqual(self.obs['none']['bar'], 'No matches')
        self.assertTrue(self.obs['none']['barNoHit'])

    def test_clearing_the_search_lights_a_section_again(self):
        self.assertEqual(len(self.obs['after']['here']), 1)
        self.assertNotEqual(self.obs['after']['bar'], 'No matches')


class RailRoomTests(_Base, unittest.TestCase):
    """dev/changelog/2139: crossing a card boundary left the section above lit while only a
    few pixels of it showed under the top bar; a section stays lit only while it has room
    under the reading line."""
    SCENARIO = 'rail_room'

    def test_a_sliver_of_a_section_gives_way_to_the_next(self):
        self.assertEqual(self.obs['sliver'], [self.obs['ids'][1]])

    def test_a_section_with_room_stays_lit(self):
        self.assertEqual(self.obs['plenty'], [self.obs['ids'][0]])

    def test_a_section_a_jump_lands_on_is_lit(self):
        self.assertEqual(self.obs['landed'], [self.obs['ids'][1]])


if __name__ == '__main__':
    unittest.main()


class YamlValidateTests(_Base, unittest.TestCase):
    """The config.yaml tab's Validate button (dev/changelog/1044)."""
    SCENARIO = 'yaml_validate'

    def test_nothing_is_shown_before_a_check(self):
        self.assertEqual(self.obs['opened']['text'], '')

    def test_validate_sends_the_editor_text_and_saves_nothing(self):
        paths = [p['path'] for p in self.obs['posts']]
        self.assertEqual(paths, ['/api/settings/validate'] * 2)
        self.assertEqual(self.obs['posts'][0]['body'], {'text': 'recording: bad\n'})

    def test_problems_are_counted_listed_and_escaped(self):
        bad = self.obs['bad']
        self.assertIn('b-fail', bad['badge'])
        self.assertIn('1 problem', bad['text'])
        self.assertEqual(bad['items'], ['yaml-error', 'yaml-warning'])
        self.assertIn('Line 2', bad['text'])
        self.assertIn('<b>a section</b>', bad['text'])
        self.assertFalse(bad['markup'])

    def test_an_edit_marks_the_result_stale(self):
        self.assertIn('b-abort', self.obs['edited']['badge'])
        self.assertIn('Not checked', self.obs['edited']['text'])

    def test_clean_text_says_valid(self):
        self.assertIn('b-done', self.obs['good']['badge'])
        self.assertEqual(self.obs['good']['text'], 'Valid')


class RefusedSaveTests(_Base, unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-23 "A refused setting save left the control showing what was
    not stored": the baseline moved before the request, so after a 400 the box kept the
    refused value; a refused switch stayed flipped
    with its gated rows dimmed."""
    SCENARIO = 'refused'

    def test_an_emptied_number_box_gets_its_number_back(self):
        self.assertTrue(self.obs['before'])
        self.assertEqual(self.obs['after'], self.obs['before'])

    def test_a_refused_switch_flips_back_and_its_rows_undim(self):
        self.assertTrue(self.obs['switchChecked'])
        self.assertGreater(self.obs['dimmedAtOnce'], 0, 'the dim still follows the switch at once')
        self.assertEqual(self.obs['gatedAfter'], self.obs['gatedAtOpen'])

    def test_a_refused_choice_goes_back(self):
        self.assertEqual(self.obs['selAfter'], self.obs['selBefore'])

    def test_each_change_was_sent(self):
        self.assertEqual(self.obs['sent'], ['watchdog.poll_interval_seconds',
                                            'recording.post_process.enabled',
                                            'recording.post_process.format'])
