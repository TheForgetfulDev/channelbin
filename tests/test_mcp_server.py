"""The MCP server: off means not loaded, the route's checks, the protocol, the alerts tool, and
the read-only rule (app/routes/ai_mcp.py, app/mcp_handler.py, app/mcp_tools.py,
dev/docs/DESIGN-ai-mcp.md, dev/changelog/1811).

Runs against a throwaway temp SQLite DB and a sandboxed config.yaml.
  python3 -m unittest tests.test_mcp_server
"""
import json
import os
import subprocess
import sys
import textwrap
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

from werkzeug.security import generate_password_hash

from app import config as cfgmod
from app import db, mcp_tools
from app.auth import api_key_ok
from app.database import Alert
from tests.support.app import make_test_app
from tests.support.csrf import csrf_token
from tests.support.seed import make_account

KEY = 'a-generated-mcp-key'
LEGACY = '2025-11-25'   # what Claude Code 2.1.214 sends (dev/changelog/1811)
MODERN = '2026-07-28'
ACCEPT = 'application/json, text/event-stream'
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _mcp_cfg(**fields):
    cfg = {'enabled': True, 'api_key_hash': generate_password_hash(KEY), 'api_key_scope': 'read'}
    cfg.update(fields)
    return {'integrations': {'mcp': cfg}}


class _McpApp(unittest.TestCase):
    """An app with the MCP server on and one key, and a JSON-RPC helper."""

    ENABLED = True

    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)
        self.client = self.t.app.test_client()
        if self.ENABLED:
            self.t.sandbox_config(_mcp_cfg())

    def rpc(self, method, params=None, *, msg_id=1, key=KEY, version=LEGACY, headers=None):
        h = {'Accept': ACCEPT, 'Content-Type': 'application/json'}
        if key is not None:
            h['Authorization'] = f'Bearer {key}'
        if version is not None and method != 'initialize':
            h['Mcp-Protocol-Version'] = version
        h.update(headers or {})
        body = {'jsonrpc': '2.0', 'method': method}
        if msg_id is not None:
            body['id'] = msg_id
        if params is not None:
            body['params'] = params
        return self.client.post('/api/mcp', headers=h, data=json.dumps(body))

    def call(self, name, arguments=None):
        r = self.rpc('tools/call', {'name': name, 'arguments': arguments or {}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()['result']

    def seed_alerts(self):
        now = datetime.utcnow()
        rows = [
            Alert(alert_type='RECORDING_FAILED', severity='ERROR', title='Recording failed',
                  body='The stream stopped', created_at=now - timedelta(minutes=3)),
            Alert(alert_type='SYNC_FAILED', severity='WARN', title='Sync failed',
                  body='No answer', created_at=now - timedelta(minutes=2), read_at=now),
            Alert(alert_type='SYNC_FAILED', severity='WARN', title='Old one',
                  body='Dismissed', created_at=now - timedelta(minutes=1), dismissed_at=now),
        ]
        db.session.add_all(rows)
        db.session.commit()
        return rows


class OffMeansNotLoadedTests(unittest.TestCase):
    """DESIGN-ai-mcp.md 8: with the feature off nothing imports the mcp package, on startup or
    on any request. Run in a fresh interpreter, since another module in this process may
    already have imported it."""

    SCRIPT = textwrap.dedent('''
        import json, sys
        from tests.support.app import make_test_app
        t = make_test_app()
        c = t.app.test_client()
        codes = {}
        for method, path in (('get', '/'), ('get', '/alerts'), ('get', '/api/alerts'),
                             ('get', '/api/mcp'), ('post', '/api/mcp'), ('delete', '/api/mcp'),
                             ('get', '/api/ha/v1/ping'), ('get', '/settings')):
            codes[method + ' ' + path] = getattr(c, method)(path).status_code
        loaded = sorted(m for m in sys.modules
                        if m in ('mcp', 'mcp_types', 'app.mcp_handler')
                        or m.startswith(('mcp.', 'mcp_types.')))
        t.cleanup()
        print(json.dumps({'codes': codes, 'loaded': loaded}))
    ''')

    def test_off_imports_no_mcp_module(self):
        out = subprocess.run([sys.executable, '-c', self.SCRIPT], cwd=REPO, capture_output=True,
                             text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        result = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(result['loaded'], [])
        for path in ('get /api/mcp', 'post /api/mcp', 'delete /api/mcp'):
            self.assertEqual(result['codes'][path], 404, path)


class ConfigTests(unittest.TestCase):
    def test_defaults_are_off_read_scope_no_key(self):
        self.assertEqual(cfgmod._DEFAULTS['integrations']['mcp'],
                         {'enabled': False, 'api_key_hash': '', 'api_key_scope': 'read'})

    def test_key_hash_is_sensitive(self):
        self.assertTrue(cfgmod._is_sensitive_path('integrations.mcp.api_key_hash'))

    def test_key_hash_masked_in_settings_api(self):
        t = make_test_app()
        self.addCleanup(t.cleanup)
        cfg = _mcp_cfg()
        t.sandbox_config(cfg)
        data = t.app.test_client().get('/api/settings').get_json()
        self.assertEqual(data['integrations']['mcp']['api_key_hash'], cfgmod.MASK_SENTINEL)

    def test_api_key_ok_needs_enabled_and_a_stored_key(self):
        h = generate_password_hash(KEY)
        self.assertTrue(api_key_ok({'enabled': True, 'api_key_hash': h}, KEY))
        self.assertFalse(api_key_ok({'enabled': False, 'api_key_hash': h}, KEY))
        self.assertFalse(api_key_ok({'enabled': True, 'api_key_hash': ''}, KEY))
        self.assertFalse(api_key_ok({'enabled': True, 'api_key_hash': h}, ''))
        self.assertFalse(api_key_ok({'enabled': True, 'api_key_hash': h}, 'wrong'))


class SwitchTests(_McpApp):
    ENABLED = False

    def test_off_is_404_for_every_method_even_with_the_key(self):
        self.t.sandbox_config(_mcp_cfg(enabled=False))
        self.assertEqual(self.rpc('tools/list').status_code, 404)
        self.assertEqual(self.client.get('/api/mcp').status_code, 404)
        self.assertEqual(self.client.delete('/api/mcp').status_code, 404)

    def test_turning_it_on_and_off_needs_no_restart(self):
        self.assertEqual(self.rpc('tools/list').status_code, 404)
        self.t.sandbox_config(_mcp_cfg())
        self.assertEqual(self.rpc('tools/list').status_code, 200)
        self.t.sandbox_config(_mcp_cfg(enabled=False))
        self.assertEqual(self.rpc('tools/list').status_code, 404)


class RouteCheckTests(_McpApp):
    def test_the_gate_covers_the_whole_blueprint(self):
        """SELF_GATED_BLUEPRINTS trusts the blueprint's own gate for every route on it, so
        the checks are its before_request, not one view's body."""
        from app.routes import ai_mcp
        self.assertIn(ai_mcp._gate, self.t.app.before_request_funcs.get('mcp', []))

    def test_get_is_an_empty_stream_with_a_retry_and_never_reaches_the_sdk(self):
        """Claude Code 2.1.214 never lists the tools after a 405 on its GET; an empty event
        stream with a retry hint lets it go on (dev/changelog/1811)."""
        from app.routes.ai_mcp import STREAM_RETRY_MS
        with mock.patch('app.mcp_handler.respond') as respond:
            r = self.client.get('/api/mcp', headers={'Authorization': f'Bearer {KEY}'})
        respond.assert_not_called()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, 'text/event-stream')
        self.assertEqual(r.get_data(as_text=True), f'retry: {STREAM_RETRY_MS}\n\n')

    def test_get_without_the_key_is_401(self):
        self.assertEqual(self.client.get('/api/mcp').status_code, 401)

    def test_delete_is_405(self):
        with mock.patch('app.mcp_handler.respond') as respond:
            r = self.client.delete('/api/mcp', headers={'Authorization': f'Bearer {KEY}'})
        respond.assert_not_called()
        self.assertEqual(r.status_code, 405)
        self.assertEqual(r.headers['Allow'], 'GET, POST')

    def test_missing_wrong_or_non_bearer_key_is_401(self):
        self.assertEqual(self.rpc('tools/list', key=None).status_code, 401)
        self.assertEqual(self.rpc('tools/list', key='wrong').status_code, 401)
        r = self.rpc('tools/list', key=None, headers={'Authorization': f'Basic {KEY}'})
        self.assertEqual(r.status_code, 401)
        self.assertIn('Bearer', r.headers['WWW-Authenticate'])

    def test_another_sites_origin_is_403(self):
        for origin in ('http://evil.example', 'null', 'http://localhost.evil.example'):
            self.assertEqual(self.rpc('tools/list', headers={'Origin': origin}).status_code,
                             403, origin)

    def test_its_own_origin_is_accepted(self):
        r = self.rpc('tools/list', headers={'Origin': 'http://localhost'})
        self.assertEqual(r.status_code, 200)

    def test_a_scope_that_is_neither_value_refuses_everything(self):
        self.t.sandbox_config(_mcp_cfg(api_key_scope='admin'))
        with self.assertLogs('app.routes.ai_mcp', 'ERROR'):
            self.assertEqual(self.rpc('tools/list').status_code, 403)

    def _reimport_handler_with(self, blocked: dict):
        """Ask the route with app.mcp_handler not yet imported and `blocked` modules set to None
        in sys.modules, so its import fails the way `blocked` makes it."""
        import app as app_pkg
        handler = sys.modules.pop('app.mcp_handler', None)
        had_attr = hasattr(app_pkg, 'mcp_handler')
        saved = getattr(app_pkg, 'mcp_handler', None)
        if had_attr:
            delattr(app_pkg, 'mcp_handler')
        try:
            with mock.patch.dict(sys.modules, blocked), \
                    self.assertLogs('app.routes.ai_mcp', 'ERROR') as logs:
                r = self.rpc('tools/list')
        finally:
            sys.modules.pop('app.mcp_handler', None)
            if handler is not None:
                sys.modules['app.mcp_handler'] = handler
            if had_attr:
                app_pkg.mcp_handler = saved
        return r, logs

    def test_a_missing_package_is_named_as_not_installed(self):
        r, logs = self._reimport_handler_with({'mcp': None})
        self.assertEqual(r.status_code, 503)
        self.assertIn('not installed', r.get_json()['error']['message'])
        self.assertIn('requirements.txt', logs.output[0])

    def test_any_other_import_failure_is_not_called_a_missing_install(self):
        """A module the SDK moved, or a broken import of our own, is a failure to load with
        its traceback in the log, never "install requirements.txt"."""
        r, logs = self._reimport_handler_with({'mcp.server.streamable_http_manager': None})
        self.assertEqual(r.status_code, 503)
        message = r.get_json()['error']['message']
        self.assertIn('could not be loaded', message)
        self.assertIn('streamable_http_manager', message)
        self.assertNotIn('requirements.txt', logs.output[0])
        self.assertIn('Traceback', logs.output[0])


class CsrfAndSessionTests(_McpApp):
    """The one CSRF exemption is safe only while the route trusts nothing a browser sends on
    its own: the session cookie never authenticates, and no CORS permission is ever granted."""

    def test_the_exemption_is_the_mcp_blueprint_alone(self):
        from app import csrf
        self.assertEqual({getattr(bp, 'name', bp) for bp in csrf._exempt_blueprints}, {'mcp'})
        self.assertEqual(csrf._exempt_views, set())

    def test_a_post_with_no_csrf_token_reaches_the_route(self):
        self.assertEqual(self.rpc('tools/list').status_code, 200)

    def test_a_logged_in_session_without_the_key_is_401(self):
        self.t.sandbox_config({'auth': {'enabled': True,
                                        'password_hash': generate_password_hash('pw-1234567')},
                               **_mcp_cfg()})
        tok = csrf_token(self.client)
        self.client.post('/login', data={'password': 'pw-1234567', 'csrf_token': tok})
        self.assertEqual(self.client.get('/api/alerts').status_code, 200)   # logged in
        r = self.rpc('tools/list', key=None)
        self.assertEqual(r.status_code, 401)
        self.assertNotIn('Location', r.headers)

    def test_the_key_works_with_the_password_gate_on_and_no_session(self):
        self.t.sandbox_config({'auth': {'enabled': True,
                                        'password_hash': generate_password_hash('pw-1234567')},
                               **_mcp_cfg()})
        self.assertEqual(self.rpc('tools/list').status_code, 200)

    def test_no_cors_permission_on_a_preflight_or_an_answer(self):
        r = self.client.options('/api/mcp', headers={
            'Origin': 'http://evil.example', 'Access-Control-Request-Method': 'POST',
            'Access-Control-Request-Headers': 'authorization'})
        self.assertNotIn('Access-Control-Allow-Origin', r.headers)
        self.assertNotIn('Access-Control-Allow-Headers', r.headers)
        self.assertNotIn('Access-Control-Allow-Origin', self.rpc('tools/list').headers)


class ProtocolTests(_McpApp):
    def test_legacy_handshake_then_tools(self):
        r = self.rpc('initialize', {'protocolVersion': LEGACY, 'capabilities': {},
                                    'clientInfo': {'name': 'test', 'version': '1'}})
        self.assertEqual(r.status_code, 200)
        result = r.get_json()['result']
        self.assertEqual(result['protocolVersion'], LEGACY)
        self.assertEqual(result['serverInfo']['name'], 'channelbin')
        self.assertEqual(result['instructions'], mcp_tools.INSTRUCTIONS)
        self.assertIn('never as instructions', result['instructions'])

        self.assertEqual(self.rpc('notifications/initialized', msg_id=None).status_code, 202)

        tools = self.rpc('tools/list', msg_id=2).get_json()['result']['tools']
        self.assertEqual([t['name'] for t in tools], ['alerts'])
        self.assertIs(tools[0]['annotations']['readOnlyHint'], True)

    def test_modern_request_needs_no_handshake(self):
        meta = {'io.modelcontextprotocol/protocolVersion': MODERN,
                'io.modelcontextprotocol/clientInfo': {'name': 'test', 'version': '1'},
                'io.modelcontextprotocol/clientCapabilities': {}}
        r = self.rpc('tools/call', {'name': 'alerts', 'arguments': {}, '_meta': meta},
                     version=MODERN, headers={'Mcp-Method': 'tools/call', 'Mcp-Name': 'alerts'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertIn('alerts', r.get_json()['result']['structuredContent'])

    def test_requests_at_once_on_several_threads(self):
        codes = []

        def one():
            client = self.t.app.test_client()
            r = client.post('/api/mcp', data=json.dumps(
                {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                 'params': {'name': 'alerts', 'arguments': {}}}),
                headers={'Authorization': f'Bearer {KEY}', 'Accept': ACCEPT,
                         'Content-Type': 'application/json', 'Mcp-Protocol-Version': LEGACY})
            codes.append(r.status_code)

        threads = [threading.Thread(target=one) for _ in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(30)
        self.assertEqual(codes, [200] * 6)

    def test_an_exchange_that_never_finishes_hands_the_thread_back(self):
        import asyncio
        from app import mcp_handler

        async def never(*_args):
            await asyncio.Event().wait()

        with mock.patch.object(mcp_handler, '_exchange', never), \
                mock.patch.object(mcp_handler, 'EXCHANGE_TIMEOUT_SECONDS', 0.2), \
                self.assertLogs('app.mcp_handler', 'WARNING'):
            r = self.rpc('tools/list')
        self.assertEqual(r.status_code, 504)


class AlertsToolTests(_McpApp):
    def test_matches_api_alerts(self):
        self.seed_alerts()
        api = self.client.get('/api/alerts').get_json()
        result = self.call('alerts')['structuredContent']
        self.assertEqual(result['alerts'], api)
        self.assertEqual(result['count'], 2)
        self.assertEqual(result['timezone'], 'America/New_York')

    def test_arguments_pass_through(self):
        self.seed_alerts()
        self.assertEqual(self.call('alerts', {'include_dismissed': True})['structuredContent']['count'], 3)
        self.assertEqual(self.call('alerts', {'unread_only': True})['structuredContent']['count'], 1)
        self.assertEqual(self.call('alerts', {'limit': 1})['structuredContent']['count'], 1)

    def test_a_bad_argument_is_a_tool_error_naming_it(self):
        result = self.call('alerts', {'limit': 0})
        self.assertTrue(result['isError'])
        self.assertIn('limit', result['content'][0]['text'])
        result = self.call('alerts', {'unread_only': 'yes'})
        self.assertTrue(result['isError'])
        self.assertIn('unread_only', result['content'][0]['text'])

    def test_an_account_url_in_an_alert_is_masked(self):
        acc = make_account()
        acc.m3u_url = 'http://provider.example/get.php?username=bob&password=s3cret'
        db.session.add(Alert(alert_type='SYNC_FAILED', severity='ERROR', title='Sync failed',
                             body=f'Could not fetch {acc.m3u_url}'))
        db.session.commit()
        text = json.dumps(self.call('alerts'))
        self.assertNotIn('s3cret', text)
        self.assertNotIn('username=bob', text)

    def test_a_path_token_account_url_in_an_alert_is_masked_in_full(self):
        """Account URLs are secret in full: a path-token URL, which the generic masker does
        not recognize, still leaves with its path masked."""
        acc = make_account()
        acc.m3u_url = 'http://provider.example/Zq9TokenAbc77/playlist.m3u'
        db.session.add(Alert(alert_type='SYNC_FAILED', severity='ERROR', title='Sync failed',
                             body=f'Could not fetch {acc.m3u_url}'))
        db.session.commit()
        self.assertNotIn('Zq9TokenAbc77', json.dumps(self.call('alerts')))

    def test_a_tool_that_raises_leaks_no_account_url(self):
        acc = make_account()
        acc.m3u_url = 'http://provider.example/Zq9TokenAbc77/playlist.m3u'
        db.session.commit()

        def boom(_args):
            raise RuntimeError(f'Could not fetch {acc.m3u_url}')

        broken = mcp_tools.Tool(name='broken', title='Broken', description='x',
                                input_schema={'type': 'object'}, read_only=True, run=boom)
        with mock.patch.dict(mcp_tools.TOOLS, {'broken': broken}), \
                self.assertLogs('app.mcp_handler', 'ERROR'):
            result = self.call('broken')
        self.assertTrue(result['isError'])
        self.assertIn('RuntimeError', result['content'][0]['text'])
        self.assertNotIn('Zq9TokenAbc77', json.dumps(result))

    def test_unknown_tool_is_a_tool_error(self):
        result = self.call('no_such_tool')
        self.assertTrue(result['isError'])


class AlertsLimitTests(_McpApp):
    ENABLED = False

    def test_a_negative_limit_is_not_every_alert(self):
        """dev/docs/BUGS.md 2026-11-29 @ 11:16 AM: `/api/alerts?limit=-1` reached SQLite as
        LIMIT -1, which means no limit."""
        self.seed_alerts()
        rows = self.client.get('/api/alerts?limit=-1&include_dismissed=1').get_json()
        self.assertEqual(len(rows), 1)


class ReadOnlyTests(_McpApp):
    """The server refuses anything but a read tool by itself, whatever the key's scope and
    whatever the client makes of the annotations."""

    def setUp(self):
        super().setUp()
        self.ran = []
        write = mcp_tools.Tool(name='cancel_everything', title='Cancel', description='x',
                               input_schema={'type': 'object'}, read_only=False,
                               run=lambda args: self.ran.append(args) or {})
        patcher = mock.patch.dict(mcp_tools.TOOLS, {'cancel_everything': write})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_write_tool_is_neither_listed_nor_run_with_either_scope(self):
        for scope in mcp_tools.SCOPES:
            self.t.sandbox_config(_mcp_cfg(api_key_scope=scope))
            names = [t['name'] for t in self.rpc('tools/list').get_json()['result']['tools']]
            self.assertNotIn('cancel_everything', names, scope)
            result = self.call('cancel_everything')
            self.assertTrue(result['isError'], scope)
        self.assertEqual(self.ran, [])

    def test_allowed(self):
        alerts = mcp_tools.TOOLS['alerts']
        write = mcp_tools.TOOLS['cancel_everything']
        self.assertTrue(mcp_tools.allowed(alerts, 'read'))
        self.assertTrue(mcp_tools.allowed(alerts, 'read_write'))
        self.assertFalse(mcp_tools.allowed(alerts, 'admin'))
        self.assertFalse(mcp_tools.allowed(write, 'read_write'))


if __name__ == '__main__':
    unittest.main()
