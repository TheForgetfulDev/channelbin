"""The AI MCP page under Setup and its History (dev/changelog/1815).

The page's routes are an ordinary CSRF-protected page's, separate from the AI apps' route: they
generate the key (shown once, only its hash saved), delete it (turning the server off in the same
save), and turn the server on (refused with no key) and off. Every one, and every request an AI
app makes or has refused, is a line in mcp_events, written only by app/mcp_history.py.
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy.exc import OperationalError
from werkzeug.security import check_password_hash, generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config as cfgmod  # noqa: E402
from app import database as dbm  # noqa: E402
from app import db, mcp_history, mcp_tools  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.csrf import csrf_token  # noqa: E402

KEY = 'a-test-mcp-key'
ACCEPT = 'application/json, text/event-stream'


def _mcp(**fields):
    cfg = {'enabled': True, 'api_key_hash': generate_password_hash(KEY), 'api_key_scope': 'read'}
    cfg.update(fields)
    return {'integrations': {'mcp': cfg}}


class _Page(unittest.TestCase):
    CSRF = False

    def setUp(self):
        self.t = make_test_app(csrf=self.CSRF)
        self.addCleanup(self.t.cleanup)
        self.client = self.t.app.test_client()

    def mcp_cfg(self):
        return (cfgmod.load_config().get('integrations') or {}).get('mcp') or {}

    def kinds(self):
        db.session.remove()
        return [r.kind for r in dbm.McpEvent.query.order_by(dbm.McpEvent.id).all()]

    def page(self, path='/ai-mcp'):
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def rpc(self, method, params=None, key=KEY, headers=None):
        h = {'Accept': ACCEPT, 'Content-Type': 'application/json',
             'Mcp-Protocol-Version': '2025-11-25'}
        if key is not None:
            h['Authorization'] = f'Bearer {key}'
        h.update(headers or {})
        body = {'jsonrpc': '2.0', 'id': 1, 'method': method}
        if params is not None:
            body['params'] = params
        return self.client.post('/api/mcp', headers=h, data=json.dumps(body))


class KeyTests(_Page):
    def test_a_generated_key_is_answered_once_and_only_its_hash_is_saved(self):
        r = self.client.post('/api/ai-mcp/key')
        self.assertEqual(r.status_code, 200)
        key = r.get_json()['key']
        self.assertEqual(len(key), 64)
        self.assertFalse(r.get_json()['replaced'])
        stored = self.mcp_cfg()['api_key_hash']
        self.assertNotEqual(stored, key)
        self.assertTrue(check_password_hash(stored, key))
        self.assertNotIn(key, self.page())
        self.assertEqual(self.kinds(), [dbm.MCP_KEY_GENERATED])

    def test_a_new_key_replaces_the_old_one_and_says_so(self):
        first = self.client.post('/api/ai-mcp/key').get_json()['key']
        r = self.client.post('/api/ai-mcp/key').get_json()
        self.assertTrue(r['replaced'])
        stored = self.mcp_cfg()['api_key_hash']
        self.assertTrue(check_password_hash(stored, r['key']))
        self.assertFalse(check_password_hash(stored, first))
        self.assertEqual(self.kinds(), [dbm.MCP_KEY_GENERATED, dbm.MCP_KEY_REPLACED])
        self.assertIn('The old key stopped working.', self.page())

    def test_deleting_the_key_turns_the_server_off_in_the_same_save(self):
        self.t.sandbox_config(_mcp())
        r = self.client.delete('/api/ai-mcp/key')
        self.assertEqual(r.status_code, 200)
        cfg = self.mcp_cfg()
        self.assertEqual(cfg['api_key_hash'], '')
        self.assertFalse(cfg['enabled'])
        self.assertEqual(self.kinds(), [dbm.MCP_TURNED_OFF, dbm.MCP_KEY_DELETED])
        self.assertEqual(self.client.delete('/api/ai-mcp/key').status_code, 409)
        # The AI apps' route is off again: the same 404 as any unknown address.
        self.assertEqual(self.rpc('tools/list').status_code, 404)


class PowerTests(_Page):
    def test_on_is_refused_with_no_key(self):
        r = self.client.post('/api/ai-mcp/power', json={'on': True})
        self.assertEqual(r.status_code, 400)
        self.assertIn('Generate a key', r.get_json()['error'])
        self.assertFalse(self.mcp_cfg().get('enabled'))
        self.assertEqual(self.kinds(), [])

    def test_on_and_off_are_saved_and_written_once_each(self):
        self.t.sandbox_config(_mcp(enabled=False))
        for on in (True, True, False):
            self.assertEqual(self.client.post('/api/ai-mcp/power', json={'on': on}).status_code, 200)
        self.assertFalse(self.mcp_cfg()['enabled'])
        self.assertEqual(self.kinds(), [dbm.MCP_TURNED_ON, dbm.MCP_TURNED_OFF])
        self.client.post('/api/ai-mcp/power', json={'on': True})
        self.assertEqual(self.rpc('tools/list').status_code, 200)


class CsrfTests(_Page):
    CSRF = True

    def test_the_page_routes_need_the_token_and_the_ai_route_never_does(self):
        self.assertEqual(self.client.post('/api/ai-mcp/key').status_code, 400)
        self.assertEqual(self.client.post('/api/ai-mcp/power', json={'on': False}).status_code, 400)
        self.assertEqual(self.client.delete('/api/ai-mcp/key').status_code, 400)
        token = csrf_token(self.client, '/ai-mcp')
        self.assertEqual(self.client.post('/api/ai-mcp/key',
                                          headers={'X-CSRFToken': token}).status_code, 200)


class PageStateTests(_Page):
    def test_never_set_up(self):
        body = self.page()
        self.assertIn('AI apps cannot connect yet', body)
        self.assertIn('data-act="key-generate"', body)
        self.assertNotIn('Generate a new key', body)
        self.assertIn('Nothing yet.', body)

    def test_off_says_the_memory_comes_back_only_when_it_was_loaded(self):
        self.t.sandbox_config(_mcp(enabled=False))
        with mock.patch.dict(sys.modules):
            sys.modules.pop('app.mcp_handler', None)
            body = self.page()
        self.assertIn('AI MCP is turned off', body)
        self.assertNotIn('comes back the next time ChannelBin restarts', body)
        with mock.patch.dict(sys.modules, {'app.mcp_handler': object()}):
            body = self.page()
        self.assertIn('about 40 MB, comes back the next time ChannelBin restarts', body)

    def test_on_names_the_last_request_and_recent_wrong_keys(self):
        self.t.sandbox_config(_mcp())
        body = self.page()
        self.assertIn('No AI app has connected in the last 30 days.', body)
        self.rpc('tools/call', {'name': 'alerts', 'arguments': {}})
        body = self.page()
        self.assertIn('Last request', body)
        self.assertIn('it read Alerts.', body)
        self.rpc('tools/list', key='wrong')
        self.rpc('tools/list', key=None)
        body = self.page()
        self.assertIn('it was refused: no key sent.', body)
        self.assertIn('2 requests in the last hour were refused for a missing or wrong key', body)

    def test_on_but_answering_nothing_says_why(self):
        self.t.sandbox_config(_mcp(api_key_scope='everything'))
        body = self.page()
        self.assertIn('Every request is refused: the key', body)
        self.assertIn('scope in config.yaml is "everything"', body)
        self.t.sandbox_config(_mcp())
        now = datetime.utcnow()
        db.session.add(dbm.McpEvent(kind=dbm.MCP_LOAD_FAILED, at=now, first_at=now,
                                    detail='The mcp package is not installed.'))
        db.session.commit()
        with mock.patch.dict(sys.modules):
            sys.modules.pop('app.mcp_handler', None)
            body = self.page()
        self.assertIn('Every request is refused: the MCP code could not load.', body)
        self.assertIn('it was refused: the MCP code could not load.', body)

    def test_the_connect_details_use_the_address_and_never_a_key(self):
        self.t.sandbox_config(_mcp())
        body = self.page()
        self.assertIn('claude mcp add --transport http channelbin http://localhost/api/mcp '
                      '--header &#34;Authorization: Bearer PASTE-YOUR-KEY&#34;', body)
        self.assertIn('opened at localhost', body)
        self.t.sandbox_config({'flask': {'public_url': 'http://dvr.home.arpa:5000'}})
        body = self.page()
        self.assertIn('http://dvr.home.arpa:5000/api/mcp', body)
        self.assertIn("ChannelBin's address from Settings", body)

    def test_the_read_list_is_the_registry(self):
        body = self.page()
        for tool in mcp_tools.TOOLS.values():
            self.assertTrue(tool.summary.strip(), tool.name)
            self.assertIn(tool.title.replace("'", '&#39;'), body)


class HistoryWritesTests(_Page):
    def setUp(self):
        super().setUp()
        self.t.sandbox_config(_mcp())

    def rows(self):
        db.session.remove()
        return dbm.McpEvent.query.order_by(dbm.McpEvent.id).all()

    def test_a_connect_names_the_ai_app_and_a_read_what_it_asked(self):
        self.rpc('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                'clientInfo': {'name': 'claude-code', 'version': '2.1.214'}})
        self.rpc('tools/call', {'name': 'list_recordings', 'arguments': {'limit': 5}})
        connected, read = [r for r in self.rows() if r.kind != dbm.MCP_LOADED]
        self.assertEqual((connected.kind, connected.client), (dbm.MCP_CONNECTED, 'claude-code 2.1.214'))
        self.assertEqual((read.kind, read.tool, read.detail),
                         (dbm.MCP_READ, 'list_recordings', 'limit: 5'))
        self.assertEqual(read.address, '127.0.0.1')

    def test_a_tool_that_cannot_answer_is_a_problem_line_with_what_it_said(self):
        self.rpc('tools/call', {'name': 'recording_story', 'arguments': {'recording_id': 999999}})
        row = self.rows()[-1]
        self.assertEqual((row.kind, row.tool), (dbm.MCP_TOOL_FAILED, 'recording_story'))
        self.assertIn('recording_id: 999999', row.detail)
        self.assertIn('Error', self.page('/ai-mcp?hist=problems'))

    def test_refusals_from_one_address_are_one_counted_row_per_run(self):
        for _ in range(3):
            self.rpc('tools/list', key='wrong')
        self.rpc('tools/list', key=None)
        rows = self.rows()
        self.assertEqual([(r.kind, r.detail, r.count) for r in rows],
                         [(dbm.MCP_REFUSED_KEY, 'Wrong key', 3), (dbm.MCP_REFUSED_KEY, 'No key sent', 1)])
        self.assertNotIn('wrong', ' '.join(r.detail + r.client for r in rows if r.detail != 'Wrong key'))
        rows[0].at = rows[0].at - mcp_history.REFUSAL_RUN_GAP - timedelta(seconds=1)
        db.session.commit()
        self.rpc('tools/list', key='wrong')
        self.assertEqual([r.count for r in self.rows()], [3, 1, 1])
        self.assertIn('Wrong key, 3 times', self.page())

    def test_a_page_on_another_site_is_a_refusal_naming_its_origin(self):
        self.rpc('tools/list', headers={'Origin': 'http://tv-tools.example'})
        row = self.rows()[-1]
        self.assertEqual((row.kind, row.detail), (dbm.MCP_REFUSED_ORIGIN, 'http://tv-tools.example'))
        self.assertIn('Origin http://tv-tools.example', self.page())

    def test_the_first_request_after_the_package_is_loaded_says_so(self):
        import app as app_pkg
        # As in a fresh process: neither imported nor bound on the package.
        with mock.patch.dict(sys.modules), mock.patch.dict(vars(app_pkg)):
            sys.modules.pop('app.mcp_handler', None)
            vars(app_pkg).pop('mcp_handler', None)
            self.rpc('tools/list')
            self.rpc('tools/list')
        self.assertEqual([r.kind for r in self.rows()], [dbm.MCP_LOADED])

    def test_a_line_older_than_the_keep_window_goes_at_the_next_write(self):
        old = datetime.utcnow() - timedelta(days=mcp_history.KEEP_DAYS + 1)
        db.session.add(dbm.McpEvent(kind=dbm.MCP_TURNED_ON, at=old, first_at=old))
        db.session.commit()
        self.rpc('tools/list', key='wrong')
        self.assertEqual([r.kind for r in self.rows()], [dbm.MCP_REFUSED_KEY])

    def test_a_history_that_cannot_be_written_never_refuses_the_request(self):
        broken = mock.patch.object(db.session, 'commit',
                                   side_effect=OperationalError('x', {}, Exception('disk I/O error')))
        with broken, self.assertLogs('app.mcp_history', 'WARNING') as logs:
            r = self.rpc('tools/call', {'name': 'alerts', 'arguments': {}})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()['result'].get('isError'), r.get_json())
        self.assertIn('could not write', logs.output[0])
        # The gate's own refusals still answer as they should.
        with broken, self.assertLogs('app.mcp_history', 'WARNING'):
            self.assertEqual(self.rpc('tools/list', key='wrong').status_code, 401)
            self.assertEqual(self.rpc('tools/list', headers={'Origin': 'http://x.example'}).status_code, 403)

    def test_a_refused_origin_is_counted_per_address_whatever_the_origin(self):
        for origin in ('http://a.example', 'http://b.example', 'http://c.example'):
            self.rpc('tools/list', headers={'Origin': origin})
        rows = self.rows()
        self.assertEqual([(r.kind, r.count, r.detail) for r in rows],
                         [(dbm.MCP_REFUSED_ORIGIN, 3, 'http://c.example')])

    def test_a_connect_the_server_did_not_accept_is_no_line(self):
        self.rpc('initialize', {'clientInfo': {'name': 'half-broken'}})
        self.assertNotIn(dbm.MCP_CONNECTED, [r.kind for r in self.rows()])

    def test_a_call_to_a_tool_it_may_not_use_is_a_problem_line(self):
        self.rpc('tools/call', {'name': 'cancel_everything', 'arguments': {}})
        row = self.rows()[-1]
        self.assertEqual((row.kind, row.tool), (dbm.MCP_TOOL_FAILED, 'cancel_everything'))
        self.assertIn('No tool named', row.detail)

    def test_no_key_and_a_wrong_key_say_different_things(self):
        self.rpc('tools/list', key=None)
        self.rpc('tools/list', key='wrong')
        body = self.page()
        self.assertIn('It sent no key.', body)
        self.assertIn('An AI app with an old key does this', body)

    def test_an_unknown_kind_is_refused_by_the_writer(self):
        with self.assertRaises(ValueError):
            mcp_history.record('something_else')


class HistoryPageTests(_Page):
    def test_chips_filter_and_the_page_shows_more_on_request(self):
        now = datetime.utcnow()
        for i in range(mcp_history.PAGE + 3):
            at = now - timedelta(minutes=i)
            db.session.add(dbm.McpEvent(kind=dbm.MCP_READ, at=at, first_at=at, tool='alerts',
                                        address='10.0.0.2'))
        db.session.add(dbm.McpEvent(kind=dbm.MCP_REFUSED_ORIGIN, at=now, first_at=now,
                                    address='10.0.0.9', detail='http://x.example'))
        db.session.commit()
        body = self.page()
        self.assertEqual(body.count('<li class="act-row" data-kind="'), mcp_history.PAGE)
        self.assertIn('Show 4 more', body)
        self.assertIn('data-hist="problems"', body)
        problems = self.page('/ai-mcp?hist=problems')
        self.assertEqual(problems.count('<li class="act-row" data-kind="'), 1)
        self.assertIn('Sent from another website', problems)
        everything = self.page(f'/ai-mcp?shown={mcp_history.PAGE * 2}')
        self.assertEqual(everything.count('<li class="act-row" data-kind="'), mcp_history.PAGE + 4)
        self.assertEqual(everything.count('<div class="act-lead"><span class="badge'), mcp_history.PAGE + 4)

    def test_the_tab_follows_the_address_and_a_history_link_keeps_it(self):
        self.t.sandbox_config(_mcp())
        self.assertIn('data-tab="connect" role="tab" aria-selected="true"', self.page())
        self.assertIn('data-tab="settings" role="tab" aria-selected="true"', self.page('/ai-mcp?tab=settings'))
        self.assertIn('data-tab="connect" role="tab" aria-selected="true"', self.page('/ai-mcp?tab=nope'))
        self.assertIn('data-tab="history" role="tab" aria-selected="true"', self.page('/ai-mcp?hist=problems'))
        now = datetime.utcnow()
        db.session.add(dbm.McpEvent(kind=dbm.MCP_REFUSED_KEY, at=now, first_at=now, detail='Wrong key'))
        db.session.commit()
        self.assertIn('href="/ai-mcp?hist=problems&amp;tab=history"', self.page())
        self.assertIn('href="/ai-mcp?tab=history"', self.page())

    def test_the_big_numbers_count_every_kept_line_not_the_pages_newest(self):
        now = datetime.utcnow()
        db.session.add_all([
            dbm.McpEvent(kind=dbm.MCP_READ, at=now, first_at=now, tool='alerts', count=1),
            dbm.McpEvent(kind=dbm.MCP_TOOL_FAILED, at=now, first_at=now, tool='alerts', count=1),
            dbm.McpEvent(kind=dbm.MCP_LOADED, at=now, first_at=now, count=1),
            dbm.McpEvent(kind=dbm.MCP_REFUSED_KEY, at=now, first_at=now, detail='Wrong key', count=5),
            dbm.McpEvent(kind=dbm.MCP_KEY_GENERATED, at=now, first_at=now)])
        db.session.commit()
        with mock.patch.object(mcp_history, 'MAX_ROWS', 1):
            got = mcp_history.summary()
        self.assertEqual((got['requests'], got['refused']), (2, 5))
        self.assertIsNotNone(got['key_made'])

    def test_the_settings_switch_is_off_without_a_key_and_says_the_next_state(self):
        body = self.page('/ai-mcp?tab=settings')
        self.assertIn('data-act="power" data-to="on" aria-label="AI MCP is on" disabled', body)
        self.assertIn('Generate a key first.', body)
        self.t.sandbox_config(_mcp())
        on = self.page('/ai-mcp?tab=settings')
        self.assertIn('data-to="off" aria-label="AI MCP is on" checked', on)
        self.assertNotIn('disabled', on[on.index('data-act="power"'):on.index('data-act="power"') + 120])

    def test_every_kind_has_its_own_sentence_and_chip(self):
        for kind in dbm.MCP_EVENT_KINDS:
            row = dbm.McpEvent(id=1, kind=kind, at=datetime.utcnow(), first_at=datetime.utcnow(),
                               address='10.0.0.2', client='', tool='alerts', detail='', count=1)
            line = mcp_history.describe(row)
            self.assertNotIn('Unknown entry', line['what'], kind)
            self.assertIn(mcp_history.bucket_of(line), (mcp_history.REQUESTS, mcp_history.PROBLEMS,
                                                         mcp_history.CHANGES), kind)


class SettingsFieldRouteTests(unittest.TestCase):
    """The switch, the key's hash and its scope are the AI MCP page's to write: the generic
    settings save took all three, with none of the page's checks or History
    (dev/docs/BUGS.md 2026-12-06)."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()

    def tearDown(self):
        self.t.cleanup()

    def test_the_field_route_refuses_the_pages_leaves(self):
        from app.config import load_config
        for path, value in (('integrations.mcp.enabled', True),
                            ('integrations.mcp.api_key_hash', 'x'),
                            ('integrations.mcp.api_key_scope', 'read_write'),
                            ('integrations.mcp.tools_off', [])):
            res = self.client.post('/api/settings/field', json={'path': path, 'value': value})
            self.assertEqual(res.status_code, 400, path)
            self.assertIn('AI MCP page', res.get_json()['error'])
        mcp = load_config()['integrations']['mcp']
        self.assertFalse(mcp['enabled'])
        self.assertFalse(mcp.get('api_key_hash'))

if __name__ == '__main__':
    unittest.main()
