"""The filename designer as a STEP inside the Recording Profile modal (dev/changelog/1161),
driven in jsdom.

What it must do: open in the profile modal's own panel, never as a second overlay (one
Escape handler, one scroll lock - DESIGN.md 15.1); start from the profile's template and
cleanup lists, or from the global ones when the profile has none; hand the template and
both lists back to the profile form on Use template and write nothing itself, so they are
saved with the profile; leave the form's typed values and buttons working; step back one
level per Escape; and leave the Settings host saving to config as before.

`tests/support/profile_designer.mjs` drives it and reports observations; every assertion
lives here. jsdom computes no layout, so the step at 375px is browser work.
"""
import json
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'profile_designer.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is None:
        proc = subprocess.run([shutil.which('node'), HARNESS, REPO],
                              capture_output=True, text=True, cwd=REPO, timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout}\n{proc.stderr[-4000:]}')
        _RESULT = json.loads(proc.stdout)
    return _RESULT


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class _Base:
    SCENARIO = ''

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()[cls.SCENARIO]
        if 'error' in cls.obs:
            raise AssertionError(f'{cls.SCENARIO} threw:\n{cls.obs["error"]}')

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])


class SettingsListTests(_Base, unittest.TestCase):
    """The editor is a Settings list (design/standard.md 4.14): the rows moved out of fieldsets
    into Basic and Advanced, and nothing about what is saved changed."""
    SCENARIO = 'settings_list'

    def test_it_opens_on_basic_with_the_four_common_groups_of_fields(self):
        first = self.obs['first']
        self.assertEqual(first['view'], 'basic')
        self.assertEqual(first['bars'], 1)
        self.assertEqual(first['basic'], ['Name', 'Filename template', 'Pre-record padding',
                                          'Post-record padding', 'Auto-delete after'])
        self.assertGreater(first['advanced'], 5)
        self.assertEqual(first['fieldsets'], 0)

    def test_the_bar_switches_the_view_and_is_never_drawn_twice(self):
        self.assertEqual(self.obs['advanced']['view'], 'advanced')
        self.assertEqual(self.obs['advanced']['bars'], 1)
        self.assertEqual(self.obs['back']['view'], 'basic')
        self.assertEqual(self.obs['back']['bars'], 1)

    def test_a_bad_number_in_a_hidden_row_opens_advanced_and_sends_nothing(self):
        refused = self.obs['refused']
        self.assertEqual(refused['view'], 'advanced')
        self.assertEqual(refused['sent'], 0)
        self.assertEqual(refused['toasts'][0]['type'], 'error')
        self.assertIn('Stall timeout', refused['toasts'][0]['msg'])

    def test_a_save_sends_every_field_hidden_ones_included(self):
        body = self.obs['saved'][0]
        self.assertEqual(body['stall_timeout_seconds'], 45)
        for key in ('name', 'filename_template', 'restart_delay_seconds', 'retention_days',
                    'pre_check_enabled', 'move_when_account_full'):
            self.assertIn(key, body)


class HealthCheckSettingsListTests(_Base, unittest.TestCase):
    SCENARIO = 'hc_settings_list'

    def test_it_opens_on_advanced_with_three_basic_rows(self):
        self.assertEqual(self.obs['view'], 'advanced')
        self.assertEqual(self.obs['basic'], ['Name', 'Test duration', 'Wait between channels'])

    def test_a_zero_in_a_row_is_sent_as_zero_and_a_blank_as_inherit(self):
        body = self.obs['saved'][0]
        self.assertEqual(body['connect_retries'], 0)
        self.assertIsNone(body['test_duration_seconds'])
        self.assertIsNone(body['screenshots_enabled'])


class UseTemplateThenSaveTests(_Base, unittest.TestCase):
    SCENARIO = 'use_template_then_save'

    def test_the_step_is_the_same_overlay(self):
        self.assertEqual(self.obs['inStep']['modals'], 1)
        self.assertTrue(self.obs['inStep']['designer'])
        self.assertFalse(self.obs['inStep']['profile_form'])
        self.assertEqual(self.obs['inStep']['title'], 'Filename template')
        self.assertTrue(self.obs['inStep']['designerEmbedded'])

    def test_the_step_does_not_claim_to_save(self):
        self.assertEqual(self.obs['inStep']['primary'], 'Use template')

    def test_it_starts_from_the_profiles_own_template_and_lists(self):
        self.assertEqual(self.obs['startTpl'], '{title} P')
        self.assertEqual(self.obs['startRemove'], ['live'])

    def test_use_template_returns_to_the_form_with_its_typed_values(self):
        self.assertEqual(self.obs['back'], self.obs['before'])
        self.assertEqual(self.obs['after']['name'], 'Sports edited')
        self.assertEqual(self.obs['after']['hidden'], '{date} {title}')
        self.assertIn('remove live', self.obs['after']['summary'])

    def test_the_designer_writes_nothing_itself(self):
        self.assertEqual(self.obs['after']['sent_before_profile_save'], [])

    def test_the_profile_save_carries_the_template_and_both_lists(self):
        body = self.obs['save']['body']
        self.assertEqual(self.obs['save']['method'], 'PUT')
        self.assertEqual(body['filename_template'], '{date} {title}')
        self.assertEqual(body['filename_tags_remove'], ['live'])
        self.assertEqual(body['filename_tags_replace'], [])
        self.assertEqual(body['name'], 'Sports edited')


class EscapeLadderTests(_Base, unittest.TestCase):
    SCENARIO = 'escape_ladder'

    def test_escape_in_the_picker_returns_to_the_designer(self):
        self.assertTrue(self.obs['picker']['picker'])
        self.assertTrue(self.obs['designer']['designer'])
        self.assertEqual(self.obs['designer']['modals'], 1)

    def test_escape_in_the_designer_returns_to_the_profile_not_closed(self):
        self.assertTrue(self.obs['profile']['profile_form'])
        self.assertEqual(self.obs['profile']['modals'], 1)
        self.assertFalse(self.obs['profile']['designerEmbedded'])

    def test_leaving_without_use_template_keeps_the_old_value(self):
        self.assertEqual(self.obs['hidden'], '{title} P')

    def test_cancel_returns_to_the_profile_too(self):
        self.assertTrue(self.obs['afterCancel']['profile_form'])

    def test_escape_on_the_profile_form_closes_it(self):
        self.assertEqual(self.obs['closed']['modals'], 0)


class BlankProfileTests(_Base, unittest.TestCase):
    SCENARIO = 'blank_profile_starts_from_global'

    def test_the_form_says_it_inherits(self):
        self.assertIn('Uses the global template', self.obs['summary'])
        self.assertTrue(self.obs['clearHidden'])

    def test_the_designer_starts_from_the_global_template_and_lists(self):
        self.assertEqual(self.obs['startTpl'], '{date} - {title} GLOBAL')
        self.assertEqual(self.obs['startRemove'], ['hd'])

    def test_using_it_makes_it_the_profiles_own(self):
        self.assertEqual(self.obs['hidden'], '{date} - {title} GLOBAL')
        self.assertTrue(self.obs['clearShown'])
        body = self.obs['save']['body']
        self.assertEqual(self.obs['save']['method'], 'POST')
        self.assertEqual(body['filename_tags_remove'], ['hd'])


class ClearToGlobalTests(_Base, unittest.TestCase):
    SCENARIO = 'clear_to_global'

    def test_clearing_sends_no_template_and_empty_lists(self):
        self.assertEqual(self.obs['hidden'], '')
        self.assertIn('Uses the global template', self.obs['summary'])
        body = self.obs['save']['body']
        self.assertIsNone(body['filename_template'])
        self.assertEqual(body['filename_tags_remove'], [])


class CloseFromStepTests(_Base, unittest.TestCase):
    SCENARIO = 'close_from_step'

    def test_the_x_closes_everything_and_a_reopen_works(self):
        self.assertEqual(self.obs['closed']['modals'], 0)
        self.assertEqual(self.obs['reopened']['modals'], 1)
        self.assertTrue(self.obs['reopened']['designer'])


class SettingsHostTests(_Base, unittest.TestCase):
    SCENARIO = 'settings_host'

    def test_settings_saves_to_config_and_closes(self):
        self.assertEqual(self.obs['opened']['primary'], 'Save')
        self.assertEqual(self.obs['posts'], ['/api/filename-template'])
        self.assertTrue(self.obs['saved'])
        self.assertEqual(self.obs['afterSave']['modals'], 0)

    def test_escape_in_the_picker_steps_back_and_in_the_designer_closes(self):
        self.assertTrue(self.obs['back']['designer'])
        self.assertEqual(self.obs['back']['modals'], 1)
        self.assertEqual(self.obs['closedByEscape']['modals'], 0)



class SportsComboTests(_Base, unittest.TestCase):
    """The {sports:...} fields are picked from a dropdown and inserted like a {tag:...}, and
    the preview says their values come from TheSportsDB (dev/changelog/1498)."""
    SCENARIO = 'sports_combo'

    def test_the_dropdown_offers_the_fields(self):
        self.assertEqual(self.obs['options'], ['league', 'event'])

    def test_insert_puts_the_picked_field_at_the_cursor(self):
        self.assertEqual(self.obs['template'], '{title} - {sports:event}')

    def test_the_note_appears_only_once_the_template_has_a_field(self):
        self.assertEqual(self.obs['noteBefore'], '')
        self.assertIn('filled in from TheSportsDB', self.obs['noteAfter'])


class UnknownFieldWarningTests(_Base, unittest.TestCase):
    """The renderer leaves an unknown {sports:x} out and an unknown {x} in as typed; the warning
    says which, never "appears literally" for a field that will not appear (dev/changelog/1498)."""
    SCENARIO = 'unknown_fields'

    def test_an_unknown_sports_field_is_said_to_be_left_out(self):
        self.assertEqual(self.obs['sports'], '{sports:bogus} is not a variable - it will be left out of '
                                             'the filename.')

    def test_an_unknown_plain_field_still_appears_literally(self):
        self.assertEqual(self.obs['plain'], '{bogus} is not a variable - it will appear literally in '
                                            'the filename.')

    def test_both_kinds_are_named_separately(self):
        self.assertIn('appear literally', self.obs['both'])
        self.assertIn('left out', self.obs['both'])


if __name__ == '__main__':
    unittest.main()
