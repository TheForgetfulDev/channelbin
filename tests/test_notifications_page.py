"""The Alerts page's Notifications tab against the design it was built from.

Mockup 106 (dev/changelog/2136): the services as rows, Delivery as a Settings list, every kind
of alert as a table with one sentence on when it fires; DESIGN.md 15.2 and 15.7 for what a
service's "added" means and the one writer of its region. What the tab's script does is
tests/test_notifications_page_js.py; this file holds the markup and the payload it reads.
"""
import json
import re
import unittest
from unittest.mock import patch

from tests.support.app import make_test_app


def _cfg(services=None, routing=None):
    """A config with a known notifications block.

    The route calls load_config() at run time, so make_test_app overrides cannot reach
    it (CLAUDE.md §Testing) - patching the module's own reference is the only way to
    make what the page renders deterministic.
    """
    return {
        'flask': {'public_url': 'http://dvr.local:5000'},
        'notifications': {
            'push_rate_limit_seconds': 90,
            'services': services if services is not None else {},
            'routing': routing or {},
        },
    }


class NotificationsPageConformanceTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _html(self, cfg=None):
        with patch('app.routes.settings.load_config', return_value=cfg or _cfg()):
            return self.client.get('/settings/notifications').get_data(as_text=True)

    def _boot(self, cfg=None):
        html = self._html(cfg)
        blob = re.search(r'<script type="application/json" id="notif-boot">(.*?)</script>',
                         html, re.S)
        self.assertIsNotNone(blob, 'the page carries no boot payload')
        return json.loads(blob.group(1))

    def test_page_has_exactly_one_h1(self):
        """DESIGN.md 3.10: a page announces itself once, with an h1.

        This surface opened on an <h2> and had no h1 at all - the second of the two
        conformance gaps the chunk-4 design round logged against shipped code.
        """
        self.assertEqual(len(re.findall(r'<h1[ >]', self._html())), 1)

    def test_the_services_and_kinds_are_drawn_by_the_script_alone(self):
        """DESIGN.md 15.7: one writer for a region. The server renders the empty containers and
        the payload; notifications.js draws the rows, their count and the Add menu from it."""
        html = self._html(_cfg({'pushover': {'enabled': True, 'url': 'pover://x'}}))
        self.assertIn('<div id="nt-svc-rows"></div>', html)
        self.assertIn('<div id="nt-kinds-table"></div>', html)
        self.assertNotIn('data-svc="pushover"', html)

    def test_added_is_derived_from_enabled_or_a_stored_url(self):
        """DESIGN.md 15.2: added and enabled are two different things, and `added`
        needs no new config key - it is "enabled, or a URL is stored".

        The paused-but-configured service is the case that matters: it keeps its card,
        and therefore its URL, instead of vanishing when it is switched off.
        """
        boot = self._boot(_cfg({
            'pushover': {'enabled': True, 'url': 'pover://tok@user'},
            'smtp2go': {'enabled': False, 'url': 'mailtos://u:p@mail.smtp2go.com/x'},
            'discord': {'enabled': False, 'url': ''},
        }))
        self.assertTrue(boot['services']['pushover']['added'])
        self.assertTrue(boot['services']['smtp2go']['added'], 'a paused service lost its card')
        self.assertFalse(boot['services']['discord']['added'])

    def test_every_known_service_is_offered_even_when_unconfigured(self):
        """`Add a service` can only offer what the payload names, so the payload
        carries every service the app supports - not only the configured ones."""
        from app.notifications import SERVICE_LABELS
        boot = self._boot(_cfg({}))
        self.assertEqual(set(boot['services']), set(SERVICE_LABELS))

    def test_routing_covers_every_alert_type_that_can_still_be_raised(self):
        """A type missing from config.yaml is still routable: the payload is
        ALERT_TYPES merged over what is stored, never just what is stored.

        Minus the retired ones (dev/changelog/928): nothing raises those, so a row for them
        would be a switch that cannot do anything. They keep their ALERT_TYPES label so
        existing rows still render everywhere alerts are shown - this page is the one place
        that deliberately does not list them."""
        from app.alerts import ALERT_TYPES, RETIRED_ALERT_TYPES
        boot = self._boot(_cfg({}, {'CONVERSION_FAILED': {'in_app': False, 'push_services': []}}))
        self.assertEqual(set(boot['routing']), set(ALERT_TYPES) - RETIRED_ALERT_TYPES)
        self.assertFalse(boot['routing']['CONVERSION_FAILED']['in_app'])

    def test_routing_drops_push_targets_that_are_not_services(self):
        """A stale key left in config.yaml must not reach the page: the dropdown
        renders labels from the service map, and an unknown key has none."""
        boot = self._boot(_cfg({}, {'CONVERSION_FAILED': {
            'in_app': True, 'push_services': ['pushover', 'gone_service']}}))
        self.assertEqual(boot['routing']['CONVERSION_FAILED']['push_services'], ['pushover'])

    def test_each_kind_carries_its_sentence(self):
        """The kind's key gives way to one short sentence on when or why it fires; seven whose
        names say it have none (mockup 106, dev/changelog/2133 and 2136)."""
        from app.alerts import ALERT_TYPES
        boot = self._boot(_cfg({}))
        for key, row in boot['routing'].items():
            self.assertEqual(row['desc'], ALERT_TYPES[key].get('desc', ''), key)
        self.assertEqual(sorted(k for k, r in boot['routing'].items() if not r['desc']), [
            'CONFIG_FILE_MISSING', 'EPG_SOURCE_FETCH_FAILED', 'EXAMPLES_INCOMPLETE',
            'LINEUP_CONVERSION_STOPPED', 'NOTIFICATION_SERVICE_SEND_FAILED',
            'SEARCH_INDEX_REBUILD_FAILED', 'SYNC_FAILED'])

    def test_a_kind_nothing_raises_is_not_offered(self):
        """RECORDING_OVER_CONNECTION_LIMIT has had no writer since dev/changelog/854; a row for it
        was a switch and a push that could never fire (dev/changelog/2136)."""
        self.assertNotIn('RECORDING_OVER_CONNECTION_LIMIT', self._boot(_cfg({}))['routing'])

    def test_the_tab_never_says_routing(self):
        """The tab says Save or Saved and never "routing" (mockup 106, dev/changelog/2132). The
        words a person reads are the template's and the strings notifications.js draws."""
        import os
        html = re.sub(r'<script\b.*?</script>', '', self._html(), flags=re.S)
        self.assertNotRegex(html.lower(), r'\brouting\b')
        js = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               'static', 'js', 'notifications.js'), encoding='utf-8').read()
        # Comments and the code names (the payload's key, the save route) are not words a
        # person reads.
        js = re.sub(r'/\*.*?\*/|//[^\n]*', '', js, flags=re.S)
        js = js.replace('BOOT.routing', '').replace('/api/notifications/routing', '')
        self.assertNotRegex(js.lower(), r'\brouting\b')

    def test_delivery_is_a_settings_list(self):
        """design/standard.md 4.14: Basic and Advanced at its top, kept for this tab; ChannelBin's
        address says it is also on Settings."""
        html = self._html()
        self.assertIn('<section class="card setlist" id="nt-delivery" data-view="basic" '
                      'data-tier-pref="notifications_settings_view">', html)
        self.assertRegex(html, r'data-path="flask.public_url" data-tier="basic"')
        self.assertRegex(html, r'data-path="notifications.push_rate_limit_seconds" data-tier="advanced"')
        self.assertIn('<div class="fl-also"><a href="/settings#sec-system">Also on Settings, System', html)

    def test_a_kinds_name_wraps(self):
        """dev/docs/BUGS.md 2026-12-21 (Push to cut off at 1024): held to one line, the longest
        kind's name held its column at 450px."""
        import os
        css = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                'static', 'css', 'style.css'), encoding='utf-8').read()
        self.assertRegex(css, r'#nt-kinds td\.pc-main \.row-name \{ white-space: normal; \}')

    def test_delivery_opens_on_the_view_last_chosen(self):
        from app import db
        from app.database import UserPref
        db.session.add(UserPref(key='notifications_settings_view', value='"advanced"'))
        db.session.commit()
        self.assertIn('id="nt-delivery" data-view="advanced"', self._html())


class ServiceRemovalTests(unittest.TestCase):
    """DELETE /api/notifications/services/<name>.

    Teardown releases everything the create path acquired: a removal that cleared the
    card but left the service selected in half the routing rows would silently come
    back the moment it was re-added, and a URL left behind is a credential the page
    claims it deleted.
    """

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()
        self.saved = {}

    def tearDown(self):
        self.t.cleanup()

    def _delete(self, name, cfg):
        # save_config would rewrite the REAL config.yaml, so it is captured rather
        # than run (CLAUDE.md §Testing - never touches production). The route reads the
        # raw config.yaml dict, not the merged config, so that its save persists only what
        # the user actually set (dev/changelog/727) - so that is the reader to stand in for.
        with patch('app.routes.settings._load_config_file', return_value=cfg), \
             patch('app.routes.settings.save_config',
                   side_effect=lambda c: self.saved.update(c) or []):
            return self.client.delete(f'/api/notifications/services/{name}')

    def test_removal_clears_the_url_and_the_enabled_flag(self):
        cfg = _cfg({'pushover': {'enabled': True, 'url': 'pover://tok@user'}})
        resp = self._delete('pushover', cfg)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()['success'])
        self.assertEqual(self.saved['notifications']['services']['pushover'],
                         {'enabled': False, 'url': ''})

    def test_removal_prunes_the_service_from_every_routing_row(self):
        cfg = _cfg(
            {'pushover': {'enabled': True, 'url': 'pover://tok@user'}},
            {'CONVERSION_FAILED': {'in_app': True, 'push_services': ['pushover', 'discord']},
             'SYNC_EPG_FETCH_FAILED': {'in_app': True, 'push_services': ['pushover']}},
        )
        self._delete('pushover', cfg)
        routing = self.saved['notifications']['routing']
        self.assertEqual(routing['CONVERSION_FAILED']['push_services'], ['discord'])
        self.assertEqual(routing['SYNC_EPG_FETCH_FAILED']['push_services'], [])

    def test_unknown_service_is_rejected(self):
        resp = self._delete('not_a_service', _cfg({}))
        self.assertEqual(resp.status_code, 400)
        self.assertIn('error', resp.get_json())
        self.assertEqual(self.saved, {}, 'a rejected removal still wrote config.yaml')


if __name__ == '__main__':
    unittest.main()
