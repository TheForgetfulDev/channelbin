"""Hiding a whole kind of alert, and the rule that a hidden kind is never pushed.

dev/docs/BUGS.md 2026-12-21 (a kind turned off on the Alerts page still pushed): a kind hidden
whole must not still send a push notification (mockup 106, dev/changelog/2135). Covers:
  * app/alerts.py::create_alert - a kind whose routing row has `in_app` false writes no row
    AND pushes nothing, whatever `push_services` holds; shown again, it pushes where it did.
  * app/alerts.py::routing_row / set_kind_shown - hiding stamps when and from where, keeps the
    services; a kind already hidden keeps its stamp; showing drops it.
  * the routes: POST /api/alerts/<id>/ignore {scope: 'kind'}, POST /api/alerts/kinds/<t>/show,
    and Notifications' routing save keeping the stamp (dev/changelog/2135).
  * the Hidden tab and the Alerts tab saying what is hidden, and config.yaml's checker
    accepting the stamp on a kind that has a default row.

Runs against a throwaway temp SQLite DB and the test app's sandboxed config.yaml.
  python3 -m unittest tests.test_alert_hide_kind
"""
import unittest
from datetime import datetime
from unittest.mock import patch

from app import db
from app.alerts import (HIDDEN_FROM_ALERT, HIDDEN_FROM_NOTIFY, create_alert, hidden_kinds,
                        routing_row, set_kind_shown)
from app.config import load_config
from app.database import Alert
from tests.support.app import make_test_app

KIND = 'CONCATENATION_FAILED'


def _row(kind=KIND):
    return (load_config().get('notifications', {}).get('routing', {}) or {}).get(kind) or {}


class _AppCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _route(self, kind=KIND, in_app=True, push=('pushover',)):
        resp = self.client.post('/api/notifications/routing',
                                json={kind: {'in_app': in_app, 'push_services': list(push)}})
        self.assertEqual(resp.status_code, 200)


class PushRuleTests(_AppCase):
    def test_a_hidden_kind_writes_no_row_and_pushes_nothing(self):
        """The defect: in_app false stopped the row but still pushed to push_services."""
        self._route(in_app=False, push=('pushover',))
        self.assertEqual(_row()['push_services'], ['pushover'])
        with patch('app.notifications.enqueue_push') as push:
            create_alert(KIND, title='Join failed for X')
        push.assert_not_called()
        self.assertEqual(Alert.query.filter_by(alert_type=KIND).count(), 0)

    def test_shown_again_it_pushes_where_it_did(self):
        self._route(in_app=False, push=('pushover',))
        self.assertEqual(self.client.post(f'/api/alerts/kinds/{KIND}/show').status_code, 200)
        with patch('app.notifications.enqueue_push') as push:
            create_alert(KIND, title='Join failed for X')
        push.assert_called_once()
        self.assertEqual(push.call_args[0][0], ['pushover'])
        self.assertEqual(Alert.query.filter_by(alert_type=KIND).count(), 1)


class RoutingSavePatchTests(_AppCase):
    """Notifications' save is a patch: a tab left open never undoes a Hide made from the
    Alerts page or the bell since it loaded (dev/changelog/2135)."""

    def test_a_save_naming_only_push_leaves_a_hidden_kind_hidden(self):
        self._route(push=('pushover',))
        self.client.post(f'/api/alerts/kinds/{KIND}/show')
        set_kind_shown(KIND, False, HIDDEN_FROM_ALERT)
        resp = self.client.post('/api/notifications/routing',
                                json={KIND: {'push_services': ['pushover', 'discord']}})
        self.assertEqual(resp.status_code, 200)
        row = _row()
        self.assertFalse(row['in_app'])
        self.assertEqual(row['hidden_from'], HIDDEN_FROM_ALERT)
        self.assertEqual(row['push_services'], ['pushover', 'discord'])

    def test_a_save_naming_only_in_app_keeps_the_services(self):
        self._route(push=('pushover',))
        resp = self.client.post('/api/notifications/routing', json={KIND: {'in_app': False}})
        self.assertEqual(resp.status_code, 200)
        row = _row()
        self.assertFalse(row['in_app'])
        self.assertEqual(row['push_services'], ['pushover'])
        self.assertEqual(row['hidden_from'], HIDDEN_FROM_NOTIFY)

    def test_a_kind_the_save_does_not_name_is_left_alone(self):
        set_kind_shown(KIND, False, HIDDEN_FROM_ALERT)
        self.client.post('/api/notifications/routing',
                         json={'JOB_SKIPPED': {'push_services': []}})
        self.assertFalse(_row()['in_app'])


class RoutingRowTests(unittest.TestCase):
    def test_hiding_stamps_when_and_from_where_and_keeps_the_services(self):
        row = routing_row({'in_app': True, 'push_services': ['pushover']}, False, ['pushover'],
                          HIDDEN_FROM_ALERT)
        self.assertEqual((row['in_app'], row['push_services'], row['hidden_from']),
                         (False, ['pushover'], 'alert'))
        datetime.fromisoformat(row['hidden_at'])

    def test_a_kind_already_hidden_keeps_its_stamp(self):
        old = {'in_app': False, 'push_services': [], 'hidden_at': '2026-12-01T10:00:00',
               'hidden_from': 'alert'}
        row = routing_row(old, False, [], HIDDEN_FROM_NOTIFY)
        self.assertEqual((row['hidden_at'], row['hidden_from']), ('2026-12-01T10:00:00', 'alert'))

    def test_a_kind_hidden_before_the_stamp_gets_none(self):
        row = routing_row({'in_app': False, 'push_services': []}, False, [], HIDDEN_FROM_NOTIFY)
        self.assertNotIn('hidden_at', row)

    def test_showing_drops_the_stamp(self):
        old = {'in_app': False, 'push_services': ['discord'], 'hidden_at': '2026-12-01T10:00:00',
               'hidden_from': 'notify'}
        self.assertEqual(routing_row(old, True, ['discord'], HIDDEN_FROM_NOTIFY),
                         {'in_app': True, 'push_services': ['discord']})


class HideRouteTests(_AppCase):
    def _alert(self, kind=KIND):
        a = Alert(alert_type=kind, severity='ERROR', title='Join failed for X',
                  created_at=datetime.utcnow())
        db.session.add(a)
        db.session.commit()
        return a.id

    def test_hiding_a_kind_from_an_alert(self):
        self._route(push=('pushover',))
        aid = self._alert()
        resp = self.client.post(f'/api/alerts/{aid}/ignore', json={'scope': 'kind'})
        self.assertEqual(resp.status_code, 200)
        row = _row()
        self.assertEqual((row['in_app'], row['push_services'], row['hidden_from']),
                         (False, ['pushover'], 'alert'))
        # The alerts already written stay where they are, marked Hidden on the Alerts tab.
        db.session.remove()
        self.assertIsNone(db.session.get(Alert, aid).dismissed_at)
        html = self.client.get('/alerts').get_data(as_text=True)
        self.assertIn('data-tip="New alerts of this kind are hidden.">Hidden</span>', html)

    def test_the_default_scope_is_like_this_one(self):
        aid = self._alert()
        resp = self.client.post(f'/api/alerts/{aid}/ignore')
        self.assertIn('pattern_id', resp.get_json())
        self.assertTrue(_row().get('in_app', True))

    def test_an_unknown_scope_is_refused(self):
        aid = self._alert()
        self.assertEqual(self.client.post(f'/api/alerts/{aid}/ignore',
                                          json={'scope': 'everything'}).status_code, 400)

    def test_showing_an_unknown_kind_is_not_found(self):
        self.assertEqual(self.client.post('/api/alerts/kinds/NOPE/show').status_code, 404)

    def test_notifications_save_keeps_and_makes_the_stamp(self):
        set_kind_shown(KIND, False, HIDDEN_FROM_ALERT)
        stamped = _row()['hidden_at']
        self._route(in_app=False, push=())
        self.assertEqual((_row()['hidden_at'], _row()['hidden_from']), (stamped, 'alert'))
        self._route(kind='VIEWER_REFUSED', in_app=False, push=())
        self.assertEqual(_row('VIEWER_REFUSED')['hidden_from'], 'notify')
        self._route(in_app=True, push=())
        self.assertNotIn('hidden_at', _row())


class HiddenTabTests(_AppCase):
    def test_the_hidden_tab_lists_each_kind_with_when_and_where(self):
        set_kind_shown(KIND, False, HIDDEN_FROM_ALERT)
        self._route(kind='VIEWER_REFUSED', in_app=False, push=())
        html = self.client.get('/alerts/ignored').get_data(as_text=True)
        self.assertIn('Whole kinds', html)
        self.assertIn('Join failed', html)
        self.assertIn('Hidden from an alert', html)
        self.assertIn('IPTV player refused', html)
        self.assertIn('Turned off on Notifications', html)
        self.assertIn('data-act="untype" data-arg="CONCATENATION_FAILED"', html)
        # The tab's count is the patterns and the kinds together.
        self.assertRegex(html, r'Hidden <span class="count">2</span>')

    def test_hidden_kinds_reads_a_stamp_yaml_took_for_a_time(self):
        cfg = {'notifications': {'routing': {
            KIND: {'in_app': False, 'hidden_at': datetime(2026, 12, 1, 10, 0)},
            'VIEWER_REFUSED': {'in_app': False, 'hidden_at': 'not a time'},
            'NOT_A_KIND': {'in_app': False}}}}
        kinds = {k['type']: k for k in hidden_kinds(cfg)}
        self.assertEqual(set(kinds), {KIND, 'VIEWER_REFUSED'})
        self.assertEqual(kinds[KIND]['hidden_at'], datetime(2026, 12, 1, 10, 0))
        self.assertIsNone(kinds['VIEWER_REFUSED']['hidden_at'])
        self.assertEqual(kinds['VIEWER_REFUSED']['hidden_from'], 'notify')

    def test_the_config_checker_accepts_the_stamp_on_a_kind_with_a_default_row(self):
        """LOG_ERROR has a default routing row; its stamp is not "a setting ChannelBin does not
        read"."""
        from app.config import check_config_text
        _data, problems = check_config_text(
            "notifications:\n  routing:\n    LOG_ERROR:\n      in_app: false\n"
            "      hidden_at: '2026-12-01T10:00:00'\n      hidden_from: alert\n")
        self.assertEqual([p for p in problems if 'LOG_ERROR' in (p['path'] or '')], [])


class NavTests(_AppCase):
    def test_notifications_lights_alerts_not_settings(self):
        """Notifications is a tab of the Alerts page (dev/changelog/2135)."""
        html = self.client.get('/settings/notifications').get_data(as_text=True)
        self.assertRegex(html, r'class="nav-link active" href="/alerts"')
        self.assertNotRegex(html, r'class="nav-link active" href="/settings"')
        self.assertIn('<a class="tab active" href="/settings/notifications"', html)
