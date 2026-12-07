"""Malformed request input is a 4xx with the error envelope, never a 500.

Guards dev/docs/BUGS.md 2026-09-18 @ 07:12:59 PM: a bare `int()` on a query parameter, an
unhashable JSON value handed to a dict lookup, and an unvalidated account field each raised
inside the route, so Flask answered 500 where CLAUDE.md's envelope rule wants a 4xx.
"""
import os
import unittest
from unittest import mock

from app import db
from app.database import Account
from tests.support.app import make_test_app
from tests.support.seed import make_account


class _ClientCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        # CSRF is enforced app-wide; these cases are about input validation, not the token.
        self.t.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()


class NumericQueryParamTests(_ClientCase):
    def test_a_non_numeric_alerts_limit_falls_back_to_the_default(self):
        res = self.client.get('/api/alerts?limit=abc')
        self.assertEqual(res.status_code, 200)

    def test_a_non_numeric_logs_tail_falls_back_to_the_default(self):
        # The route answers [] before parsing anything when there is no file, so the
        # cast is only reached with a real one - a sandbox file, never the live log.
        path = os.path.join(self.t._tmpdir, 'history.log')
        with open(path, 'w') as fh:
            fh.write('line\n')
        with mock.patch('app.routes.logs._log_file_path', return_value=path):
            res = self.client.get('/api/logs/history?tail=abc')
        self.assertEqual(res.status_code, 200)


class ReadinessCheckIdTests(_ClientCase):
    def test_run_answers_404_for_a_list_or_dict_check(self):
        for bad in ([], ['db_write'], {'id': 'db_write'}):
            res = self.client.post('/api/readiness/run', json={'check': bad})
            self.assertEqual(res.status_code, 404, bad)
            self.assertIn('Unknown check', res.get_json()['error'])

    def test_ignore_answers_404_for_a_list_or_dict_check(self):
        for bad in ([], {'id': 'guide_content'}):
            res = self.client.post('/api/readiness/ignore',
                                   json={'check': bad, 'ignored': True})
            self.assertEqual(res.status_code, 404, bad)
            self.assertIn('Unknown check', res.get_json()['error'])


class SyncIntervalValidationTests(_ClientCase):
    def setUp(self):
        super().setUp()
        self.acc_id = make_account('Api').id
        db.session.commit()

    def _save(self, hours):
        return self.client.post(f'/api/accounts/{self.acc_id}',
                                json={'name': 'Api', 'account_type': 'm3u',
                                      'm3u_url': 'http://x.test/a.m3u',
                                      'sync_interval_hours': hours})

    def test_the_json_api_rejects_a_non_numeric_interval_with_a_400(self):
        for bad in ('abc', '0', '-2', '1.5'):
            res = self._save(bad)
            self.assertEqual(res.status_code, 400, bad)
            self.assertIn('Sync interval', res.get_json()['error'])
        db.session.expire_all()
        self.assertIsNone(db.session.get(Account, self.acc_id).sync_interval_hours)

    def test_blank_still_means_follow_the_global_interval(self):
        res = self._save('')
        self.assertEqual(res.status_code, 200)

    def test_the_add_form_rerenders_with_the_error_instead_of_a_500(self):
        res = self.client.post('/accounts/new', data={
            'name': 'New', 'account_type': 'm3u', 'm3u_url': 'http://x.test/b.m3u',
            'sync_interval_hours': 'abc'})
        self.assertEqual(res.status_code, 200)
        self.assertIn('Sync interval must be a positive whole number',
                      res.get_data(as_text=True))
        self.assertEqual(Account.query.filter_by(name='New').count(), 0)


class NonObjectJsonBodyTests(_ClientCase):
    """A JSON body that is an array, a string or a number answers 400 on every route, which
    read it as an object and raised (dev/docs/BUGS.md 2026-12-06)."""

    URLS = ('/api/replacements/accept', '/api/iptv-output/logins',
            '/api/iptv-output/arrange/categories/1/move', '/api/sports/events/1/remove')

    def test_an_array_string_or_number_body_is_a_400(self):
        for url in self.URLS:
            for bad in ([1], 'x', 7, [], 0):
                res = self.client.post(url, json=bad)
                self.assertEqual(res.status_code, 400, (url, bad))
                self.assertIn('JSON object', res.get_json()['error'])

    def test_an_object_or_no_body_reaches_the_route(self):
        for body in ({}, None):
            res = self.client.post('/api/iptv-output/logins', json=body)
            self.assertNotIn('JSON object', (res.get_json() or {}).get('error', ''))

    def test_the_mcp_route_answers_for_itself(self):
        from app.routes.ai_mcp import MCP_PATH
        res = self.client.post(MCP_PATH, json=[{'jsonrpc': '2.0', 'method': 'ping', 'id': 1}])
        self.assertNotIn('JSON object', res.get_data(as_text=True))

class WrongTypedFieldTests(_ClientCase):
    """A field of the wrong JSON type is a 400, never a 500 or a silent yes
    (dev/docs/BUGS.md 2026-12-06)."""

    def test_a_login_whose_hosts_is_not_a_list_is_a_400(self):
        acc = make_account(name='Acct')
        db.session.commit()
        for bad in (5, True, {'a': 1}):
            res = self.client.post(f'/api/accounts/{acc.id}/logins',
                                   json={'name': 'L', 'username': 'u', 'password': 'p', 'hosts': bad})
            self.assertEqual(res.status_code, 400, bad)
            self.assertIn('hosts', res.get_json()['error'])

    def test_a_missing_delete_with_a_non_numeric_id_is_a_400(self):
        for body in ({'account_id': 'abc'}, {'group_id': 'abc'}, {'account_id': [1]}):
            res = self.client.post('/channels/missing-delete', json=body)
            self.assertEqual(res.status_code, 400, body)

    def test_a_replacement_pair_takes_only_a_real_boolean_for_picked(self):
        from app.routes.replacements import _pairs_from as _pairs
        self.assertEqual(_pairs({'pairs': [{'old_id': 1, 'new_id': 2}]}), [(1, 2, False)])
        self.assertEqual(_pairs({'pairs': [{'old_id': 1, 'new_id': 2, 'picked': True}]}), [(1, 2, True)])
        for bad in ('false', 1, 'true'):
            with self.assertRaises(ValueError, msg=bad):
                _pairs({'pairs': [{'old_id': 1, 'new_id': 2, 'picked': bad}]})

    def test_the_mcp_guide_search_names_a_when_that_is_not_text(self):
        from app import mcp_tools
        with self.assertRaises(mcp_tools.ToolArgumentError):
            mcp_tools.TOOLS['search_guide'].run({'when': [{}]})

    def test_name_match_picks_and_ids_that_are_not_lists_are_a_400(self):
        """dev/docs/BUGS.md 2026-12-06 @ 08:38 PM: a number where a list belongs raised in the loop."""
        from app.database import EpgSource
        acc = make_account(name='Acct')
        src = EpgSource(kind='url', owner_account_id=acc.id, name='S', url='http://s.test/epg.xml')
        db.session.add(src)
        db.session.commit()
        for path, body in (('accept', {'picks': 5}), ('reject', {'picks': True}),
                           ('propose-again', {'channel_ids': 7})):
            res = self.client.post(f'/api/epg-sources/{src.id}/name-matches/{path}', json=body)
            self.assertEqual(res.status_code, 400, (path, res.get_data(as_text=True)))


if __name__ == '__main__':
    unittest.main()
