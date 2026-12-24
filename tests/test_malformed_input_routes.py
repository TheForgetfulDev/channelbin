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

    def test_add_account_answers_the_error_instead_of_a_500(self):
        res = self.client.post('/api/accounts', json={
            'name': 'New', 'account_type': 'm3u', 'm3u_url': 'http://x.test/b.m3u',
            'sync_interval_hours': 'abc'})
        self.assertEqual(res.status_code, 400)
        self.assertIn('Sync interval must be a positive whole number', res.get_json()['error'])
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

class OutOfRangeNumberBodyTests(_ClientCase):
    """A JSON number `int()` or SQLite cannot take is a 400 in words on every route, not an
    OverflowError and a 500 at the routes that read one (dev/docs/BUGS.md 2026-12-22 @ 10:49:06 AM ET)."""

    BODIES = ('{"x": 1e999}', '{"x": -1e999}', '{"x": Infinity}', '{"x": NaN}',
              '{"x": [1, {"y": 100000000000000000000}]}', '{"x": -100000000000000000000000000000}')
    # Routes that read a number from the body: a setting, a recording's cancel, a group's members
    # and an IPTV output login.
    URLS = ('/api/settings/field', '/recordings/1/cancel-json',
            '/api/channel-groups/1/members/remove', '/api/iptv-output/logins')

    def _post(self, url, raw, content_type='application/json'):
        return self.client.post(url, data=raw, content_type=content_type)

    def test_each_body_is_a_400_that_says_which_problem(self):
        for url in self.URLS:
            for raw in self.BODIES:
                res = self._post(url, raw)
                self.assertEqual(res.status_code, 400, (url, raw))
                self.assertIn('too large', res.get_json()['error'])

    def test_a_body_sent_as_plain_text_is_checked_too(self):
        # channel_tests reads its body with force=True, so the type header does not shield it.
        res = self._post('/api/channel-tests/on-demand', '{"channel_ids": [1e999]}', 'text/plain')
        self.assertEqual(res.status_code, 400, res.get_data(as_text=True))
        self.assertIn('too large', res.get_json()['error'])

    def test_a_plain_text_body_that_is_not_an_object_is_left_to_the_view(self):
        # The check reads a plain-text body only for its numbers: a view that does not force
        # its body must see none, as before, and not an array it then calls .get on.
        for raw in ('[1]', '"s"', '7'):
            for url in ('/api/readiness/run', '/api/settings/field'):
                res = self._post(url, raw, 'text/plain')
                self.assertLess(res.status_code, 500, (url, raw))

    def test_a_view_that_forces_its_body_still_reads_a_plain_text_one(self):
        from flask import jsonify, request

        @self.t.app.post('/_echo-forced-body')
        def echo():
            return jsonify(request.get_json(force=True, silent=True) or {})

        res = self._post('/_echo-forced-body', '{"channel_ids": [4, 5]}', 'text/plain')
        self.assertEqual(res.get_json(), {'channel_ids': [4, 5]})

    def test_a_body_nested_a_thousand_deep_is_a_400(self):
        for content_type in ('application/json', 'text/plain'):
            res = self._post('/api/iptv-output/logins', '[' * 100000, content_type)
            self.assertEqual(res.status_code, 400, content_type)
            self.assertIn('nested too deeply', res.get_json()['error'])

    def test_the_limit_is_what_sqlite_stores(self):
        for ok in ('{"x": 9223372036854775807}', '{"x": -9223372036854775807}', '{"x": 1.5}',
                   '{"x": [0, -1, 2.5e10]}'):
            res = self._post('/api/iptv-output/logins', ok)
            self.assertNotIn('too large', (res.get_json() or {}).get('error', ''), ok)
        res = self._post('/api/iptv-output/logins', '{"x": 9223372036854775808}')
        self.assertEqual(res.status_code, 400)
        self.assertIn('too large', res.get_json()['error'])

    def test_every_route_that_changes_something_refuses_it_before_the_view_runs(self):
        from app.routes.ai_mcp import mcp_bp
        from app.routes.player_api import player_api_bp
        # The player API's token gate answers first, by design, so this sweep's request with
        # no token never reaches the check: tests/test_player_api.py sends one with a token.
        own_gate_first = {mcp_bp.name, player_api_bp.name}
        offenders = []
        swept = 0
        for rule in self.t.app.url_map.iter_rules():
            methods = (rule.methods or set()) & {'POST', 'PUT', 'PATCH', 'DELETE'}
            if not methods or rule.endpoint.split('.')[0] in own_gate_first:
                continue
            values = {a: (1 if type(c).__name__ == 'IntegerConverter' else 'x')
                      for a, c in rule._converters.items()}
            path = rule.build(values, append_unknown=False)[1]
            swept += 1
            res = self.client.open(path, method=sorted(methods)[0], data='{"x": 1e999}',
                                   content_type='application/json')
            if res.status_code != 400 or 'too large' not in (res.get_json(silent=True) or {}).get('error', ''):
                offenders.append(f'{sorted(methods)[0]} {path} -> {res.status_code}')
        self.assertGreater(swept, 100, 'the sweep reached too few routes to prove anything')
        self.assertEqual(offenders, [])


class AddressNumberTests(_ClientCase):
    """A number in a web address past what SQLite stores is no route, a 404, never a number
    bound into a query (dev/docs/BUGS.md 2026-12-23, dev/changelog/2270)."""

    #: The routes that take a number of any length and refuse a long one themselves, after
    #: their login check and in the feed's JSON (tests/test_public_listener.py holds that).
    OWN_ANSWER = {'output_feed.logo', 'output_feed.live'}

    def test_a_page_whose_id_is_past_64_bits_is_a_404(self):
        for path in ('/recordings/99999999999999999999', '/channels/99999999999999999999',
                     '/recordings/9223372036854775808'):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_the_limit_is_what_sqlite_stores(self):
        from werkzeug.routing import ValidationError
        from app.url_numbers import IntegerConverter
        conv = IntegerConverter(self.t.app.url_map)
        self.assertEqual(conv.to_python('9223372036854775807'), 9223372036854775807)
        with self.assertRaises(ValidationError):
            conv.to_python('9223372036854775808')
        self.assertEqual(IntegerConverter(self.t.app.url_map, max=10).max, 10)
        self.assertIsNone(IntegerConverter(self.t.app.url_map, any_length=True).max)
        signed = IntegerConverter(self.t.app.url_map, signed=True)
        self.assertEqual(signed.to_python('-9223372036854775807'), -9223372036854775807)
        with self.assertRaises(ValidationError):
            signed.to_python('-99999999999999999999999')
        # The largest id a page may name still reaches the view, which finds no such
        # recording and sends the person back to the list.
        self.assertEqual(self.client.get('/recordings/9223372036854775807').status_code, 302)

    def test_every_number_in_every_route_is_bounded(self):
        """Whole url_map: a rule added tomorrow with `<int:...>` is bounded by the app's
        converter, and one that asks for any length is on the short named list."""
        from app.url_numbers import IntegerConverter
        from app.json_numbers import MAX_MAGNITUDE
        unbounded, seen = set(), 0
        for rule in self.t.app.url_map.iter_rules():
            for name, conv in rule._converters.items():
                if type(conv).__name__ != 'IntegerConverter':
                    continue
                seen += 1
                self.assertIsInstance(conv, IntegerConverter, f'{rule.rule}: {name}')
                if (conv.max is None or conv.max > MAX_MAGNITUDE
                        or (conv.signed and (conv.min is None or conv.min < -MAX_MAGNITUDE))):
                    unbounded.add(rule.endpoint)
        self.assertGreater(seen, 100, 'the sweep reached too few rules to prove anything')
        self.assertEqual(unbounded, self.OWN_ANSWER)

    def test_every_route_answers_no_such_address_for_a_number_past_64_bits(self):
        """Each number of each route in turn, by every method the route takes. 405 is the
        same answer for an address another method's rule shares: no view ran."""
        offenders, swept = [], 0
        for rule in self.t.app.url_map.iter_rules():
            ints = [a for a, c in rule._converters.items() if type(c).__name__ == 'IntegerConverter']
            if rule.endpoint in self.OWN_ANSWER:
                continue
            for long_one in ints:
                values = {a: (10 ** 20 if a == long_one else
                              1 if type(c).__name__ in ('IntegerConverter', 'FloatConverter') else 'x')
                          for a, c in rule._converters.items()}
                path = rule.build(values, append_unknown=False)[1]
                for method in sorted((rule.methods or set()) - {'HEAD', 'OPTIONS'}):
                    swept += 1
                    status = self.client.open(path, method=method).status_code
                    if status not in (404, 405):
                        offenders.append(f'{method} {path} -> {status}')
        self.assertGreater(swept, 200, 'the sweep reached too few routes to prove anything')
        self.assertEqual(offenders, [])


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
