"""The Alerts page's Notifications tab in jsdom (dev/changelog/2136, mockup 106).

What the tab does lives in static/js/notifications.js, so it is driven in node by
tests/support/notifications_page.mjs over the page the app really renders:
- a kind's switch saves the moment it changes, sends only that field (a patch, so a kind hidden
  elsewhere while the tab was open stays hidden, dev/changelog/2135), and moves no row;
- a hidden kind's push button is "Not pushed" and cannot be opened;
- a tick in a kind's push list saves at once;
- a service is edited in a dialog, its address revealed only when one is stored;
- Add a service lists the services by name only (no example addresses, dev/changelog/2132), and
  saves nothing until an address is pasted.

No network, no real ffmpeg - see CLAUDE.md §Testing.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app.alerts import ALERT_TYPES, RETIRED_ALERT_TYPES
from app.notifications import SERVICE_LABELS, SERVICE_URL_HINTS
from tests.support.app import make_test_app

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'notifications_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_CFG = {
    'flask': {'public_url': 'http://dvr.local:5000'},
    'notifications': {
        'push_rate_limit_seconds': 60,
        # SMTP2Go's stored address is still its example: the Broken state.
        'services': {'pushover': {'enabled': True, 'url': 'pover://tok@user'},
                     'smtp2go': {'enabled': True, 'url': SERVICE_URL_HINTS['smtp2go']}},
        'routing': {'VIEWER_REFUSED': {'in_app': False, 'push_services': ['pushover'],
                                       'hidden_at': '2026-12-01T10:00:00', 'hidden_from': 'notify'}},
    },
}

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='notifications_page_js_')
    try:
        client = t.app.test_client()
        with patch('app.routes.settings.load_config', return_value=json.loads(json.dumps(_CFG))):
            page = client.get('/settings/notifications')
        nav = client.get('/api/nav-status')
        for resp, name in ((page, 'page.html'), (nav, 'nav.json')):
            if resp.status_code != 200:
                raise AssertionError(f'{name} answered {resp.status_code}')
            with open(os.path.join(tmp, name), 'w', encoding='utf-8') as f:
                f.write(resp.get_data(as_text=True))
        proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}')
        _RESULT = json.loads(proc.stdout)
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
        if isinstance(cls.obs, dict) and 'error' in cls.obs:
            raise AssertionError(f'{cls.SCENARIO} threw in the page:\n{cls.obs["error"]}')

    def test_the_page_ran_without_errors(self):
        self.assertEqual(self.obs['errors'], [])


class AsItOpensTests(_Base, unittest.TestCase):
    SCENARIO = 'boot'

    def test_every_kind_that_can_still_be_raised_is_a_row(self):
        self.assertEqual(sorted(self.obs['kinds']), sorted(set(ALERT_TYPES) - RETIRED_ALERT_TYPES))

    def test_the_kinds_are_in_name_order(self):
        labels = [ALERT_TYPES[k]['label'].lower() for k in self.obs['kinds']]
        self.assertEqual(labels, sorted(labels))

    def test_a_kind_shows_its_sentence_under_its_name(self):
        self.assertEqual(self.obs['descOf'], ALERT_TYPES['CONVERSION_FAILED']['desc'])

    def test_the_added_services_are_rows_and_counted(self):
        self.assertEqual(sorted(self.obs['services']), ['pushover', 'smtp2go'])
        self.assertEqual(self.obs['serviceCount'], '2')

    def test_add_a_service_lists_names_only(self):
        """No example addresses in the Add a service menu (mockup 106, dev/changelog/2132)."""
        self.assertEqual(sorted(self.obs['addMenu']),
                         sorted(v for k, v in SERVICE_LABELS.items() if k not in ('pushover', 'smtp2go')))
        for hint in SERVICE_URL_HINTS.values():
            self.assertNotIn(hint, self.obs['addMenuHtml'])

    def test_a_hidden_kind_says_it_is_not_pushed(self):
        self.assertEqual(self.obs['hiddenKindPush'], 'Not pushed')

    def test_a_shown_kind_offers_its_push(self):
        self.assertEqual(self.obs['shownKindPush'], 'Push to nowhere')
        self.assertFalse(self.obs['shownKindPushDisabled'])

    def test_the_kinds_table_is_cards_in_a_narrow_box(self):
        """dev/docs/BUGS.md 2026-12-21 (Push to cut off at 1024): beside the sidebar at 1024
        wide the card is about 726px, less than the four columns need, so the table turns into
        the phone's cards there (design/standard.md 4.10)."""
        self.assertIn('cards-under-900', self.obs['tableClass'].split())
        self.assertIn('pcard', self.obs['tableClass'].split())

    def test_delivery_has_its_basic_and_advanced_switch(self):
        self.assertTrue(self.obs['tierBar'])

    def test_opening_the_tab_writes_nothing(self):
        self.assertEqual(self.obs['pushOn'], 0)


class HideKindTests(_Base, unittest.TestCase):
    SCENARIO = 'hide_kind'

    def test_the_switch_saves_at_once_and_only_what_changed(self):
        self.assertEqual(self.obs['posts'], [{'method': 'POST', 'path': '/api/notifications/routing',
                                              'body': {'CONVERSION_FAILED': {'in_app': False}}}])

    def test_no_row_moves(self):
        self.assertTrue(self.obs['sameOrder'])

    def test_the_hidden_kind_stops_offering_a_push(self):
        self.assertEqual(self.obs['push'], 'Not pushed')
        self.assertTrue(self.obs['pushDisabled'])

    def test_it_says_saved(self):
        self.assertEqual(self.obs['toast'], 'Saved')


class RefusedSaveTests(_Base, unittest.TestCase):
    SCENARIO = 'hide_refused'

    def test_the_switch_goes_back_and_says_why(self):
        self.assertTrue(self.obs['checked'])
        self.assertFalse(self.obs['pushDisabled'])
        self.assertEqual(self.obs['toast'], 'Refused for the test')


class PushTickTests(_Base, unittest.TestCase):
    SCENARIO = 'push_tick'

    def test_the_services_that_are_on_are_offered(self):
        self.assertEqual(sorted(self.obs['offered']), ['pushover', 'smtp2go'])

    def test_a_tick_saves_at_once(self):
        self.assertEqual(self.obs['posts'], [{'method': 'POST', 'path': '/api/notifications/routing',
                                              'body': {'CONVERSION_FAILED': {'push_services': ['pushover']}}}])
        self.assertEqual(self.obs['label'], 'Push to Pushover')


class EditServiceTests(_Base, unittest.TestCase):
    SCENARIO = 'edit_service'

    def test_the_dialog_holds_the_masked_address_and_its_reveal(self):
        from app.config import MASK_SENTINEL
        self.assertEqual(self.obs['title'], 'Edit Pushover')
        self.assertEqual(self.obs['url'], MASK_SENTINEL)
        self.assertTrue(self.obs['reveal'])

    def test_save_sends_the_service_and_redraws_its_row(self):
        from app.config import MASK_SENTINEL
        self.assertEqual(self.obs['posts'], [{'method': 'POST', 'path': '/api/notifications/services/pushover',
                                              'body': {'enabled': True, 'url': MASK_SENTINEL,
                                                       'rate_limit_seconds': 30}}])
        self.assertEqual(self.obs['sub'], 'Push window: 30 s')
        self.assertEqual(self.obs['open'], 0)


class AddServiceTests(_Base, unittest.TestCase):
    SCENARIO = 'add_service'

    def test_a_new_service_starts_on(self):
        self.assertEqual(self.obs['title'], 'Add Discord')
        self.assertTrue(self.obs['on'])

    def test_nothing_is_saved_without_an_address(self):
        self.assertEqual(self.obs['postsWithNoAddress'], 0)
        self.assertEqual(self.obs['toastWithNoAddress'], 'Paste its Apprise address first.')

    def test_with_an_address_it_is_saved_and_leaves_the_add_menu(self):
        self.assertEqual(self.obs['posts'], [{'method': 'POST', 'path': '/api/notifications/services/discord',
                                              'body': {'enabled': True, 'url': 'discord://hook/abc',
                                                       'rate_limit_seconds': None}}])
        self.assertEqual(sorted(self.obs['services']), ['discord', 'pushover', 'smtp2go'])
        self.assertNotIn('Discord', self.obs['addMenu'])


class BrokenKeptTests(_Base, unittest.TestCase):
    SCENARIO = 'broken_kept'

    def test_the_dialog_says_the_address_is_the_example(self):
        self.assertEqual(self.obs['before'], 'Broken')
        self.assertTrue(self.obs['notice'])

    def test_a_save_that_leaves_the_address_alone_keeps_it_broken(self):
        """The address arrives masked, so an untouched field sends the mask and the server keeps
        the stored example: the row must go on saying nothing is pushed."""
        from app.config import MASK_SENTINEL
        self.assertEqual(self.obs['posts'][0]['body']['url'], MASK_SENTINEL)
        self.assertEqual(self.obs['after'], 'Broken')
        self.assertIn('nothing is pushed', self.obs['note'])


class TwoTicksTests(_Base, unittest.TestCase):
    SCENARIO = 'two_ticks'

    def test_the_page_shows_what_the_server_took(self):
        """The first save is refused and the second, already waiting, is taken: putting the
        first back would leave the page saying less than the server holds."""
        self.assertEqual(self.obs['sent'], [
            {'CONVERSION_FAILED': {'push_services': ['pushover']}},
            {'CONVERSION_FAILED': {'push_services': ['pushover', 'smtp2go']}}])
        self.assertEqual(self.obs['label'], f"Push to Pushover and {SERVICE_LABELS['smtp2go']}")


class RemoveServiceTests(_Base, unittest.TestCase):
    SCENARIO = 'remove_service'

    def test_it_asks_first_then_removes(self):
        self.assertEqual(self.obs['asked'], 'Remove Pushover?')
        self.assertEqual(self.obs['posts'], [{'method': 'DELETE', 'path': '/api/notifications/services/pushover',
                                              'body': None}])
        self.assertEqual(self.obs['services'], ['smtp2go'])
        self.assertIn('Pushover', self.obs['addMenu'])


class TierTests(_Base, unittest.TestCase):
    SCENARIO = 'tier'

    def test_advanced_is_kept_for_next_time(self):
        self.assertEqual(self.obs['view'], 'advanced')
        self.assertEqual(self.obs['posts'], [{'method': 'POST', 'path': '/api/user-prefs/notifications_settings_view',
                                              'body': {'value': 'advanced'}}])


if __name__ == '__main__':
    unittest.main()
