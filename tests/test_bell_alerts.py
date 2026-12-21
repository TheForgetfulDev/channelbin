"""The top bar's bell: the alert payload /api/nav-status carries for it (app/routes/alerts.py::
_unread_alert_summary) and the markup it fills. The bell replaced the alert banner above every
page (design/standard.md §4.16, dev/changelog/1964); the ordering and the count split are the
banner's, from dev/changelog/923.

The banner used to show the NEWEST unread alert, so on 2026-09-11 an INFO "stream URLs were
built" note sat above four unread errors, and the nav badge was one grey count of all 207
unread alerts. The bell lists the worst first, INFO last, and counts errors and warnings apart.
What the script does with the payload is tests/test_top_bar_js.py.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
    python3 -m unittest tests.test_bell_alerts
"""
import unittest
from datetime import datetime, timedelta

from app import db
from app.database import Alert
from app.routes.alerts import BELL_ROWS
from tests.support.app import make_test_app

T0 = datetime(2026, 9, 11, 5, 0)


class _AppCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def _alert(self, severity, title, minutes=0, **kw):
        kw.setdefault('alert_type', 'TEST')
        db.session.add(Alert(severity=severity, title=title, body=kw.pop('body', ''),
                             created_at=T0 + timedelta(minutes=minutes), **kw))

    def _summary(self):
        db.session.commit()
        return self.client.get('/api/nav-status').get_json()['alerts']

    def _titles(self):
        return [a['title'] for a in self._summary()['items']]


class BellOrderTests(_AppCase):
    def test_a_newer_info_does_not_displace_an_older_error(self):
        self._alert('ERROR', 'Move failed: stale file handle', minutes=0)
        self._alert('INFO', '12 stream URL(s) were built', minutes=30)
        self.assertEqual(self._titles(), ['Move failed: stale file handle', '12 stream URL(s) were built'])

    def test_the_worst_severity_comes_first_then_the_newest(self):
        self._alert('WARN', 'Warn', minutes=20)
        self._alert('ERROR', 'Error', minutes=10)
        self._alert('CRIT', 'Crit', minutes=0)
        self._alert('WARN', 'Newer warn', minutes=30)
        self.assertEqual(self._titles(), ['Crit', 'Error', 'Newer warn', 'Warn'])

    def test_info_is_listed_but_never_counted(self):
        for i in range(3):
            self._alert('INFO', f'Info {i}', minutes=i)
        s = self._summary()
        self.assertEqual([a['title'] for a in s['items']], ['Info 2', 'Info 1', 'Info 0'])
        self.assertEqual((s['count'], s['error_count'], s['warn_count']), (3, 0, 0))

    def test_read_and_dismissed_alerts_are_not_listed(self):
        self._alert('CRIT', 'Read crit', minutes=0, read_at=T0)
        self._alert('ERROR', 'Dismissed error', minutes=1, dismissed_at=T0)
        self._alert('WARN', 'Open warn', minutes=2)
        self.assertEqual(self._titles(), ['Open warn'])

    def test_the_list_stops_at_its_length_and_the_counts_do_not(self):
        for i in range(BELL_ROWS + 3):
            self._alert('WARN', f'Warn {i}', minutes=i)
        s = self._summary()
        self.assertEqual(len(s['items']), BELL_ROWS)
        self.assertEqual(s['warn_count'], BELL_ROWS + 3)


class BellDestinationTests(_AppCase):
    """A row opens what it is about, or itself on the Alerts page (design/standard.md
    §4.16, dev/changelog/1958)."""

    def test_an_alert_with_a_subject_opens_it(self):
        self._alert('WARN', 'EPG fetch failed', source='account:5:epg-fetch', body='why')
        row = self._summary()['items'][0]
        self.assertIn('/accounts/5', row['link'])
        self.assertEqual(row['link_label'], 'Account')

    def test_an_alert_with_nothing_to_open_opens_itself_on_the_alerts_page(self):
        self._alert('ERROR', 'Postprocessor stalled', source='postprocessor')
        db.session.commit()
        a = Alert.query.filter_by(title='Postprocessor stalled').one()
        row = self._summary()['items'][0]
        self.assertEqual(row['link'], f'/alerts?open={a.id}#alert-{a.id}')
        self.assertEqual(row['link_label'], 'Alerts')

    def test_every_row_carries_show_details_and_its_words(self):
        """The row's menu (dev/changelog/2135): Show details opens the alert on the Alerts page
        with its details open, Hide alerts like this names its kind, and the severity's word and
        chip come from alerts.SEVERITY_CHIPS, the Alerts page's own."""
        self._alert('WARN', 'EPG fetch failed', source='account:5:epg-fetch', body='why')
        db.session.commit()
        a = Alert.query.filter_by(title='EPG fetch failed').one()
        row = self._summary()['items'][0]
        self.assertEqual(row['details'], f'/alerts?open={a.id}#alert-{a.id}')
        self.assertEqual((row['severity_word'], row['severity_cls']), ('Warning', 'b-warn'))
        self.assertEqual(row['alert_type'], a.alert_type)

    def test_the_alerts_page_carries_that_anchor(self):
        self._alert('ERROR', 'Postprocessor stalled', source='postprocessor')
        db.session.commit()
        a = Alert.query.filter_by(title='Postprocessor stalled').one()
        html = self.client.get('/alerts').get_data(as_text=True)
        self.assertIn(f'id="alert-{a.id}"', html)

    def test_the_age_is_rendered_server_side_and_reads_as_an_age(self):
        """Computed in Python, not from `created_at` in the browser: that key is naive UTC
        with no offset, so JS Date() would read it as local time and be off by the
        viewer's offset."""
        self._alert('ERROR', 'Sync failed')
        db.session.query(Alert).update(
            {'created_at': datetime.utcnow() - timedelta(hours=2, minutes=30, seconds=1)})
        self.assertEqual(self._summary()['items'][0]['created_age'], '2h 30m ago')


class CountSplitTests(_AppCase):
    def _seed(self):
        self._alert('CRIT', 'c')
        self._alert('ERROR', 'e')
        self._alert('WARN', 'w1')
        self._alert('WARN', 'w2')
        self._alert('INFO', 'i')
        self._alert('ERROR', 'read error', read_at=T0)
        self._alert('WARN', 'dismissed warn', dismissed_at=T0)
        db.session.commit()

    def test_nav_status_splits_unread_by_severity(self):
        self._seed()
        s = self._summary()
        self.assertEqual((s['count'], s['error_count'], s['warn_count']), (5, 2, 2))
        self.assertEqual(len(s['items']), 5)

    def test_unread_count_endpoint_carries_the_same_split(self):
        """The Alerts page refreshes the bell's count from this endpoint after each click."""
        self._seed()
        d = self.client.get('/api/alerts/unread_count').get_json()
        self.assertEqual(d, {'count': 5, 'error_count': 2, 'warn_count': 2})


class BellMarkupTests(_AppCase):
    def test_no_page_renders_the_retired_banner(self):
        for path in ('/', '/alerts', '/tags'):
            html = self.client.get(path).get_data(as_text=True)
            self.assertNotIn('alert-banner', html, path)

    def test_the_bell_is_a_button_in_both_bars_with_its_count_hidden(self):
        html = self.client.get('/').get_data(as_text=True)
        self.assertEqual(html.count('class="topchip bell" data-pop="bell"'), 2)
        self.assertEqual(html.count('<span class="bell-n" style="display:none"></span>'), 2)

    def test_the_script_loads_before_the_poller_that_calls_it(self):
        html = self.client.get('/').get_data(as_text=True)
        self.assertLess(html.index('js/nav-alerts.js'), html.index('function fetchNavStatus'))


if __name__ == '__main__':
    unittest.main()
