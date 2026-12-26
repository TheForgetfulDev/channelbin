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


class Scan20261224Tests(_ClientCase):
    """dev/docs/BUGS.md 2026-12-24: fields of the wrong type on routes added or rewritten since
    2026-12-06 raised in the view and answered 500."""

    def test_a_merged_channels_member_routes_refuse_an_id_that_is_not_a_number(self):
        from tests.support.seed import make_channel, make_group
        ch = make_channel(make_account('G'), name='One')
        group = make_group('Pair', members=[ch])
        db.session.commit()
        base = f'/api/channel-groups/{group.id}/members'
        for bad in ('abc', [1], {'a': 1}, True):
            for url, body in ((f'{base}/participation', {'channel_id': bad, 'field': 'test_enabled'}),
                              (f'{base}/participation/bulk', {'channel_ids': [bad], 'field': 'test_enabled'}),
                              (f'{base}/remove', {'channel_ids': [bad]}),
                              (f'{base}/remove', {'removals': [{'channel_id': bad}]}),
                              (f'{base}/remove', {'removals': [1]})):
                res = self.client.post(url, json=body)
                self.assertEqual(res.status_code, 400, (url, body, res.get_json()))
        # The id as a string of digits is still the channel.
        res = self.client.post(f'{base}/participation',
                               json={'channel_id': str(ch.id), 'field': 'test_enabled', 'enabled': False})
        self.assertEqual(res.status_code, 200, res.get_json())

    def test_a_checks_remove_duplicates_refuses_removals_that_are_not_objects(self):
        from tests.support.seed import make_channel, make_test_job
        job = make_test_job(channels=[make_channel(make_account('J'), name='One')])
        db.session.commit()
        url = f'/api/channel-tests/on-demand/{job.id}/remove-duplicates'
        for bad in ([1], {'a': 1}, [{'channel_id': [1]}], [{'channel_id': True}]):
            res = self.client.post(url, json={'removals': bad})
            self.assertEqual(res.status_code, 400, (bad, res.get_json()))

    def test_a_lineup_is_not_added_or_read_with_fields_of_the_wrong_type(self):
        from app import account_links
        acc = make_account('L')
        db.session.commit()
        provider = account_links.create_provider('P', [acc.id])[0]
        url = f'/api/providers/{provider.id}/provider-lineups'
        good = {'name': 'Curated', 'url': 'https://lists.example/x'}
        for over in ({'name': 5}, {'name': ['x']}, {'url': 5}, {'url': {'a': 1}},
                     {'epg_source_id': [1]}, {'epg_source_id': {'a': 1}}, {'epg_source_id': 'abc'},
                     {'epg_source_id': '9' * 30}):
            res = self.client.post(url, json={**good, **over})
            self.assertEqual(res.status_code, 400, (over, res.get_json()))
        with mock.patch('app.provider_lineups.start_refresh', return_value=(True, 'ok')):
            made = self.client.post(url, json=good)
        self.assertEqual(made.status_code, 200, made.get_json())
        lineup_id = made.get_json()['lineup_id']
        res = self.client.get(f'/api/provider-lineups/{lineup_id}?offset={"9" * 30}')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()['entries'], [])

    def test_become_a_lineup_reads_only_a_list(self):
        acc = make_account('B')
        db.session.commit()
        with mock.patch('app.lineup_conversion.offered', return_value={'name': 'B'}):
            for bad in (5, 'abc', True, {'a': 1}):
                res = self.client.post(f'/api/accounts/{acc.id}/become-lineup', json={'become_lineup': bad})
                self.assertEqual(res.status_code, 409, bad)
                self.assertEqual(res.get_json()['error'], 'Nothing was changed.')

    def test_an_account_is_not_added_with_a_password_that_is_not_text(self):
        for bad in ({'a': 1}, [1], 5):
            res = self.client.post('/api/accounts', json={
                'name': 'X', 'account_type': 'xtream', 'base_url': 'http://x.test',
                'username': 'u', 'password': bad})
            self.assertEqual(res.status_code, 400, bad)
        self.assertEqual(Account.query.filter_by(name='X').count(), 0)

    def test_a_pasted_scheme_that_is_not_text_is_refused(self):
        for bad in (5, {'a': 1}, True, [1]):
            res = self.client.post('/api/theme/scheme', json={'yaml': bad})
            self.assertEqual(res.status_code, 400, bad)

    def test_notification_routing_ignores_services_that_are_not_a_list_of_names(self):
        for bad in (5, 'pushover', [[1]], [{'a': 1}]):
            res = self.client.post('/api/notifications/routing', json={'LOG_ERROR': {'push_services': bad}})
            self.assertEqual(res.status_code, 200, (bad, res.get_json()))

    def test_hours_to_skip_past_ten_years_are_refused(self):
        from app import check_skip
        answer, why = check_skip.parse(100_000_000)
        self.assertIsNone(answer)
        self.assertIn('ten years', why)
        self.assertEqual(check_skip.parse(check_skip.HOURS_MAX), (check_skip.HOURS_MAX, None))


class QueryNumberTests(_ClientCase):
    """A number in a query string, or digits sent as text in a body, past what SQLite stores is
    read as no number at all: the route answers as it does for any other value that names
    nothing, never a 500 from the bind (dev/docs/BUGS.md 2026-12-26, dev/changelog/2346)."""

    LONG = '9' * 30

    def setUp(self):
        super().setUp()
        from tests.support.seed import seed_all
        seed_all()
        db.session.commit()

    def test_the_reader_stops_at_what_sqlite_stores(self):
        from app.json_numbers import MAX_MAGNITUDE, whole_number, whole_number_or_none
        self.assertEqual(whole_number(str(MAX_MAGNITUDE)), MAX_MAGNITUDE)
        self.assertEqual(whole_number(f'-{MAX_MAGNITUDE}'), -MAX_MAGNITUDE)
        self.assertEqual(whole_number(' 12 '), 12)
        for bad in (str(MAX_MAGNITUDE + 1), self.LONG, 'abc', '', None, True):
            with self.assertRaises((ValueError, TypeError), msg=repr(bad)):
                whole_number(bad)
            self.assertIsNone(whole_number_or_none(bad), repr(bad))

    def test_no_route_reads_a_query_number_with_a_bare_int(self):
        """`request.args.get(name, type=int)` binds a number of any length. A new read takes
        `type=whole_number` (app/json_numbers.py)."""
        import glob
        import os
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app')
        files = glob.glob(os.path.join(root, '**', '*.py'), recursive=True)
        self.assertGreater(len(files), 100)
        offenders = []
        for path in files:
            with open(path, encoding='utf-8') as fh:
                for n, line in enumerate(fh, 1):
                    if 'type=int' in line and 'json_numbers' not in path:
                        offenders.append(f'{os.path.relpath(path, root)}:{n}')
        self.assertEqual(offenders, [])

    def test_the_routes_that_bound_a_long_number_answer_without_a_500(self):
        long = self.LONG
        gets = (f'/channels?coll={long}', f'/channels?f.catchange={long}.added', f'/channels?outcat={long}',
                f'/channels?f.event={long}', f'/channels?rule={long}',
                f'/api/sports/leagues/1/auto-check?events={long}',
                f'/api/account-blocks/options?recording_id={long}',
                f'/api/providers/join-preview?account_ids={long}',
                f'/api/channel-tests/formats?channel_ids={long}',
                f'/api/channels/1/tests?after={long}',
                f'/api/channels/1/epg-offset?source_id={long}',
                f'/api/channels/1/epg-key/lookup?source_id={long}',
                f'/api/channel-hide-rules?account_id={long}',
                f'/api/channel-hide-rules/categories?account_id={long}',
                f'/channels/missing-delete/preview?channel_ids={long}')
        for path in gets:
            res = self.client.get(path)
            self.assertLess(res.status_code, 500, path)
        posts = (('/api/sports/events/1/wrong', {'match_ids': [long]}),
                 ('/api/sports/events/1/remove', {'channel_ids': [long]}),
                 ('/channels/missing-delete', {'account_id': long}),
                 ('/channels/missing-delete', {'channel_ids': [long]}),
                 ('/channels/1/profile', {'profile_id': long}))
        for path, body in posts:
            res = self.client.post(path, json=body)
            self.assertLess(res.status_code, 500, f'{path} {body}')

    def test_the_record_dialogs_account_blocks_leave_out_a_long_id(self):
        """A form read, which the whole-map sweep of GET routes cannot reach: the id went
        into `set_recording_blocks()`'s query as it came."""
        from werkzeug.datastructures import MultiDict
        from app.routes.recordings import _parse_block_form
        form = MultiDict([('block_accounts_loaded', '1'), ('block_account_ids', self.LONG),
                          ('block_account_ids', '4'), ('block_slots_4', self.LONG),
                          ('block_account_ids', '5'), ('block_slots_5', '2')])
        self.assertEqual(_parse_block_form(form), {4: None, 5: 2})

    def test_a_long_run_of_digits_typed_as_a_search_still_searches(self):
        res = self.client.get(f'/api/channels/search?q={self.LONG}')
        self.assertEqual(res.status_code, 200, res.get_json())

    def test_every_page_and_read_takes_every_query_name_as_a_long_number(self):
        """Whole url_map, every name any route reads from the query string sent at once as a
        30-digit number. One request a route, so a name a route refuses first hides the ones
        after it; the named cases above are the ones known to have reached a bind."""
        import glob
        import os
        import re
        from app import channel_search
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app')
        names = set()
        for path in glob.glob(os.path.join(root, '**', '*.py'), recursive=True):
            with open(path, encoding='utf-8') as fh:
                src = fh.read()
            names |= set(re.findall(r"args\.get(?:list)?\(\s*'([\w.]+)'", src))
        names |= {f'f.{d}' for d in channel_search.DIMENSIONS}
        self.assertGreater(len(names), 60)
        query = {name: self.LONG for name in names}
        offenders, swept = [], 0
        for rule in self.t.app.url_map.iter_rules():
            if 'GET' not in (rule.methods or ()) or rule.endpoint in ('static', 'logs.logs_stream'):
                continue
            values = {a: (1 if type(c).__name__ in ('IntegerConverter', 'FloatConverter') else 'x')
                      for a, c in rule._converters.items()}
            path = rule.build(values, append_unknown=False)[1]
            self.assertNotIn('<', path)
            swept += 1
            status = self.client.get(path, query_string=query).status_code
            if status >= 500:
                offenders.append(f'{path} -> {status}')
        self.assertGreater(swept, 150, 'the sweep reached too few routes to prove anything')
        self.assertEqual(offenders, [])


if __name__ == '__main__':
    unittest.main()
