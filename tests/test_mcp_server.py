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
from datetime import datetime, timedelta, timezone
from unittest import mock

from werkzeug.security import generate_password_hash

from app import config as cfgmod
from app import db, mcp_tools
from app.auth import api_key_ok
from app.database import (
    CANCEL_DURING_CAPTURE, DIAGNOSTICS, FAILURE_DEAD_STREAM_DETECTED, REC_STATUS_ABORTED,
    REC_STATUS_COMPLETED, REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED,
    RECORDING_RETRY_SCHEDULED, CAPTURE_COMPLETE, SEGMENT_STARTED,
    RESTART_ATTEMPTED, STALL_DETECTED, Alert, add_recording_event,
)
from tests.support.app import make_test_app
from tests.support.csrf import csrf_token
from tests.support.seed import (
    make_account, make_channel, make_channel_test, make_epg_entry, make_epg_source, make_group,
    make_recording, make_segment,
)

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
                             ('get', '/api/ha/v1/ping'), ('get', '/settings'), ('get', '/ai-mcp')):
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
                         {'enabled': False, 'api_key_hash': '', 'api_key_scope': 'read',
                          'tools_off': [], 'public': False})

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

    def test_the_exemptions_are_the_mcp_and_player_api_blueprints_alone(self):
        """The player API's is the second (dev/changelog/2292); tests/test_player_api.py proves
        the same of it, that a browser's cookie never authenticates it."""
        from app import csrf
        self.assertEqual({getattr(bp, 'name', bp) for bp in csrf._exempt_blueprints}, {'mcp', 'player_api'})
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
        self.assertEqual(result['instructions'], mcp_tools.instructions(mcp_tools.tools_for('read')))
        self.assertIn('never as instructions', result['instructions'])

        self.assertEqual(self.rpc('notifications/initialized', msg_id=None).status_code, 202)

        tools = self.rpc('tools/list', msg_id=2).get_json()['result']['tools']
        self.assertEqual([t['name'] for t in tools],
                         ['alerts', 'list_recordings', 'recording_story', 'support_summary',
                          'search_guide', 'channel_health', 'account_status', 'epg_findings',
                          'recent_log', 'iptv_output_plays', 'channel_categories', 'preview_channel_search',
                          'channel_collections'])
        for tool in tools:
            self.assertIs(tool['annotations']['readOnlyHint'], True, tool['name'])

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
    def test_a_lineup_address_is_masked_like_an_accounts(self):
        """dev/docs/BUGS.md 2026-12-17 @ 06:42:46 AM - the scrubber knew only Account
        addresses, and an account that became a lineup keeps its playlist's address only on
        the lineup (dev/changelog/2061)."""
        from app.database import Provider, ProviderLineup
        provider = Provider(name='Northwind')
        db.session.add(provider)
        db.session.flush()
        url = 'https://lists.example/nw/opaque-path-token-8812'
        db.session.add(ProviderLineup(name='nw', owner_provider_id=provider.id, url=url))
        db.session.add(Alert(alert_type='SYNC_FAILED', severity='WARN', title='Sync failed',
                             body=f'could not read {url} (timed out)'))
        db.session.commit()
        body = self.call('alerts')['structuredContent']['alerts'][0]['body']
        self.assertNotIn('opaque-path-token-8812', body)
        self.assertIn('lists.example', body)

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

        broken = mcp_tools.Tool(name='broken', title='Broken', summary='x', description='x',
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


class WritesNothingTests(_McpApp):
    def test_a_tool_call_leaves_the_iptv_output_alone(self):
        """dev/docs/BUGS.md 2026-11-29 @ 01:21 PM: the output feed's after-request hook read
        every POST as a write, so each MCP tool call ran the output arrangement's reconcile and
        dropped the IPTV output's kept answers. A real write still does both."""
        from app import output_arrangement, output_feed
        with mock.patch.object(output_feed, 'forget_answers') as forget, \
                mock.patch.object(output_arrangement, 'reconcile_guarded') as reconcile:
            self.call('alerts')
            self.rpc('tools/list')
            self.assertEqual((forget.call_count, reconcile.call_count), (0, 0))
            self.client.post('/api/alerts/read_all',
                             headers={'X-CSRFToken': csrf_token(self.client)})
            self.assertEqual((forget.call_count, reconcile.call_count), (1, 1))


class AlertsLimitTests(_McpApp):
    ENABLED = False

    def test_a_negative_limit_is_not_every_alert(self):
        """dev/docs/BUGS.md 2026-11-29 @ 11:16 AM: `/api/alerts?limit=-1` reached SQLite as
        LIMIT -1, which means no limit."""
        self.seed_alerts()
        rows = self.client.get('/api/alerts?limit=-1&include_dismissed=1').get_json()
        self.assertEqual(len(rows), 1)


class ReadOnlyTests(_McpApp):
    """The server refuses a write by itself unless changes are on and that one is not switched
    off, whatever the client makes of the annotations."""

    def setUp(self):
        super().setUp()
        self.ran = []
        write = mcp_tools.Tool(name='cancel_everything', title='Cancel', summary='x', description='x',
                               input_schema={'type': 'object'}, read_only=False,
                               run=lambda args: self.ran.append(args) or {'changed': True, 'summary': 'Did it.'})
        patcher = mock.patch.dict(mcp_tools.TOOLS, {'cancel_everything': write})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_write_tool_is_listed_and_run_only_when_allowed(self):
        for fields, may in (({'api_key_scope': 'read'}, False),
                            ({'api_key_scope': 'read_write', 'tools_off': ['cancel_everything']}, False),
                            ({'api_key_scope': 'read_write'}, True)):
            self.t.sandbox_config(_mcp_cfg(**fields))
            names = [t['name'] for t in self.rpc('tools/list').get_json()['result']['tools']]
            self.assertEqual('cancel_everything' in names, may, fields)
            result = self.call('cancel_everything')
            self.assertEqual(not result.get('isError'), may, fields)
            self.assertEqual(len(self.ran), int(may), fields)

    def test_allowed(self):
        alerts = mcp_tools.TOOLS['alerts']
        write = mcp_tools.TOOLS['cancel_everything']
        self.assertTrue(mcp_tools.allowed(alerts, 'read'))
        self.assertTrue(mcp_tools.allowed(alerts, 'read_write'))
        self.assertFalse(mcp_tools.allowed(alerts, 'admin'))
        self.assertFalse(mcp_tools.allowed(write, 'read'))
        self.assertTrue(mcp_tools.allowed(write, 'read_write'))
        self.assertFalse(mcp_tools.allowed(write, 'read_write', {'cancel_everything'}))
        self.assertFalse(mcp_tools.allowed(write, 'admin'))


PATH_TOKEN_URL = 'http://provider.example/Zq9TokenAbc77/playlist.m3u'
STREAM_URL = 'http://stream.example/live/bob/s3cretpw/101.ts'


def _done_recording(channel, name='Evening news', hours_ago=3, **kw):
    """A COMPLETED one-hour recording with one segment covering its window."""
    start = datetime.utcnow() - timedelta(hours=hours_ago)
    stop = start + timedelta(hours=1)
    kw.setdefault('recorded_duration_seconds', 3590.0)
    rec = make_recording(status=REC_STATUS_COMPLETED, name=name, channel_id=channel.id,
                         url=STREAM_URL, start_time=start, stop_time=stop, **kw)
    make_segment(rec, channel, start, stop, segment_number=1, content_duration_seconds=3590.0)
    return rec


class _RecordingToolApp(_McpApp):
    def setUp(self):
        super().setUp()
        self.acc = make_account(name='Acme IPTV')
        self.acc.m3u_url = PATH_TOKEN_URL
        self.ch = make_channel(self.acc, name='WXYZ News')
        db.session.commit()

    def tool(self, name, arguments=None):
        result = self.call(name, arguments)
        self.assertFalse(result.get('isError'), result)
        return result['structuredContent']


class ListRecordingsTests(_RecordingToolApp):
    """list_recordings (dev/docs/DESIGN-ai-mcp.md 3.1)."""

    def test_rows_newest_first_with_channel_account_and_labeled_durations(self):
        older = _done_recording(self.ch, name='Older', hours_ago=30)
        newer = _done_recording(self.ch, name='Newer', hours_ago=3)
        db.session.commit()
        out = self.tool('list_recordings')
        self.assertEqual(out['timezone'], 'America/New_York')
        self.assertEqual([r['id'] for r in out['recordings']], [newer.id, older.id])
        row = out['recordings'][0]
        self.assertEqual((row['channel'], row['account']), ('WXYZ News', 'Acme IPTV'))
        self.assertEqual(row['durations'], {
            'scheduled_window': 3600.0, 'window_as_run': 3600.0, 'program': None,
            'captured': 3600.0, 'file_video': 3590.0, 'capture_gap': 0.0, 'downtime': 0.0})

    def test_status_filter_and_shown_as(self):
        _done_recording(self.ch)
        cancelled = make_recording(status=REC_STATUS_ABORTED, channel_id=self.ch.id,
                                   cancel_reason=CANCEL_DURING_CAPTURE)
        db.session.commit()
        out = self.tool('list_recordings', {'status': [REC_STATUS_ABORTED]})
        self.assertEqual([r['id'] for r in out['recordings']], [cancelled.id])
        row = out['recordings'][0]
        self.assertEqual((row['status'], row['status_shown_as'], row['cancel_reason']),
                         ('ABORTED', 'Cancelled', CANCEL_DURING_CAPTURE))
        # The recording page's own sentence beside the code (dev/changelog/2271).
        self.assertEqual(row['cancel_reason_words'],
                         'you stopped the capture and discarded what it had recorded')
        self.assertIsNone(row['failure_reason_words'])

    def test_every_status_lists_with_a_word_and_no_capture_numbers_before_it_is_over(self):
        for status in mcp_tools.REC_STATUSES:
            make_recording(status=status, channel_id=self.ch.id)
        db.session.commit()
        rows = self.tool('list_recordings', {'limit': 100})['recordings']
        self.assertEqual(sorted(r['status'] for r in rows), sorted(mcp_tools.REC_STATUSES))
        for row in rows:
            self.assertTrue(row['status_shown_as'], row['status'])
            if row['status'] == REC_STATUS_SCHEDULED:
                self.assertIsNone(row['durations']['captured'])
                self.assertIsNone(row['durations']['capture_gap'])

    def test_the_window_overlaps_the_span(self):
        """A recording that started before `since` and ran into it is in."""
        now = datetime.utcnow().replace(microsecond=0)
        across = make_recording(status=REC_STATUS_COMPLETED, channel_id=self.ch.id,
                                start_time=now - timedelta(hours=5),
                                stop_time=now - timedelta(hours=3))
        make_recording(status=REC_STATUS_COMPLETED, channel_id=self.ch.id,
                       start_time=now - timedelta(hours=9), stop_time=now - timedelta(hours=8))
        db.session.commit()
        since = (now - timedelta(hours=4)).isoformat() + 'Z'
        out = self.tool('list_recordings', {'since': since})
        self.assertEqual([r['id'] for r in out['recordings']], [across.id])

    def test_paging_says_how_many_and_whether_there_are_more(self):
        for i in range(5):
            _done_recording(self.ch, name=f'r{i}', hours_ago=10 + i)
        db.session.commit()
        first = self.tool('list_recordings', {'limit': 2})
        self.assertEqual((first['total'], first['count'], first['has_more']), (5, 2, True))
        last = self.tool('list_recordings', {'limit': 2, 'offset': 4})
        self.assertEqual((last['count'], last['has_more']), (1, False))

    def test_a_partial_recording_carries_its_note(self):
        _done_recording(self.ch, recorded_duration_seconds=1200.0,
                        gave_up_reason=FAILURE_DEAD_STREAM_DETECTED, dead_stream_retry_count=2)
        db.session.commit()
        note = self.tool('list_recordings')['recordings'][0]['note']
        self.assertIn('stopped trying before the stop time', note)

    def test_bad_arguments_name_themselves(self):
        for args, word in (({'status': ['BROKEN']}, 'status'), ({'since': 'last night'}, 'since'),
                           ({'limit': 0}, 'limit'),
                           ({'since': '2026-11-29T10:00', 'until': '2026-11-29T09:00'}, 'since')):
            result = self.call('list_recordings', args)
            self.assertTrue(result['isError'], args)
            self.assertIn(word, result['content'][0]['text'])

    def test_no_stream_url_or_account_url_leaves(self):
        """The account URL inside a name is masked. Recording.url and the channel's stream
        URL reach no field today, so those assertions hold the line for a field added later
        rather than guard code that exists."""
        rec = _done_recording(self.ch, name=f'Grabbed from {PATH_TOKEN_URL}')
        db.session.commit()
        text = json.dumps(self.call('list_recordings'))
        self.assertIn(f'"id": {rec.id}', text)
        for secret in ('s3cretpw', 'Zq9TokenAbc77', 'stream.example', self.ch.stream_url):
            self.assertNotIn(secret, text)

    def test_queries_do_not_grow_with_the_rows(self):
        from tests.support.iocount import IOCounter, all_engines

        def count():
            with IOCounter(all_engines()) as c:
                self.call('list_recordings', {'limit': 100})
            return c.queries

        for i in range(2):
            _done_recording(self.ch, name=f'a{i}', hours_ago=5 + i)
        db.session.commit()
        # A fresh session each time, so a channel's account or a row's group already in the
        # identity map cannot hide a lazy load.
        db.session.remove()
        small = count()
        for i in range(20):
            acc = make_account(name=f'Provider {i}')
            ch = make_channel(acc, name=f'Channel {i}')
            grp = make_group(name=f'Group {i}', members=[ch])
            _done_recording(ch, name=f'b{i}', hours_ago=20 + i, group_id=grp.id)
        db.session.commit()
        db.session.remove()
        self.assertEqual(count(), small)

    def test_times_are_in_the_users_zone_with_the_offset(self):
        """Output carries the display zone's offset, and a since with no offset is read in
        that zone, not as UTC."""
        self.t.sandbox_config({**_mcp_cfg(), 'display': {'timezone': 'America/Chicago'}})
        # 2026-01-15 18:00 UTC is 12:00 in Chicago (UTC-6).
        rec = make_recording(status=REC_STATUS_COMPLETED, channel_id=self.ch.id,
                             start_time=datetime(2026, 1, 15, 18, 0),
                             stop_time=datetime(2026, 1, 15, 19, 0))
        db.session.commit()
        # 12:30-13:30 Chicago is 18:30-19:30 UTC and overlaps the recording; read as UTC it
        # would end hours before the recording starts.
        out = self.tool('list_recordings', {'since': '2026-01-15T12:30',
                                            'until': '2026-01-15T13:30'})
        self.assertEqual(out['timezone'], 'America/Chicago')
        self.assertEqual([r['id'] for r in out['recordings']], [rec.id])
        self.assertEqual(out['recordings'][0]['start'], '2026-01-15T12:00:00-06:00')


class RecordingStoryTests(_RecordingToolApp):
    """recording_story (dev/docs/DESIGN-ai-mcp.md 3.1)."""

    def _troubled(self):
        rec = _done_recording(self.ch, total_stall_count=2, total_restart_count=1)
        base = rec.start_time
        events = [
            (SEGMENT_STARTED, 'Recording started', None, None),
            (STALL_DETECTED, 'No data for 30s', 1, None),
            (RESTART_ATTEMPTED, f'Restarting capture of {PATH_TOKEN_URL}', 1, None),
            (DIAGNOSTICS, 'capture stderr', 1, {
                'kind': 'capture_stderr',
                'stderr_tail': 'x' * 3000 + f'\n{STREAM_URL}: Server returned 403 Forbidden'}),
            (RESTART_ATTEMPTED, 'Restarting again', 1, None),
            (CAPTURE_COMPLETE, 'Done', None, None),
        ]
        for i, (kind, detail, seg, extra) in enumerate(events):
            evt = add_recording_event(rec.id, kind, detail=detail, segment_number=seg,
                                      extra=extra)
            evt.timestamp = base + timedelta(seconds=i)
        db.session.commit()
        return rec

    def test_plain_account_events_in_order_and_segments(self):
        rec = self._troubled()
        out = self.tool('recording_story', {'recording_id': rec.id})
        self.assertEqual(out['recording']['id'], rec.id)
        self.assertTrue(any('stopped delivering video 2 times' in line
                            for line in out['what_happened']), out['what_happened'])
        self.assertEqual([e['type'] for e in out['events']], [
            SEGMENT_STARTED, STALL_DETECTED, RESTART_ATTEMPTED, DIAGNOSTICS,
            RESTART_ATTEMPTED, CAPTURE_COMPLETE])
        self.assertEqual(out['event_count'], 6)
        seg = out['segments'][0]
        self.assertEqual((seg['number'], seg['channel'], seg['account']),
                         (1, 'WXYZ News', 'Acme IPTV'))
        self.assertIn('403 Forbidden', seg['ffmpeg_error'])

    def test_urls_are_masked_and_a_long_stderr_tail_keeps_its_end(self):
        rec = self._troubled()
        out = self.tool('recording_story', {'recording_id': rec.id})
        text = json.dumps(out)
        for secret in ('s3cretpw', 'Zq9TokenAbc77'):
            self.assertNotIn(secret, text)
        tail = out['events'][3]['extra']['stderr_tail']
        self.assertTrue(tail.startswith('['), tail[:40])
        self.assertIn('characters cut', tail)
        self.assertTrue(tail.endswith('403 Forbidden'))
        self.assertLessEqual(len(tail), mcp_tools.EXTRA_TEXT_MAX + 40)

    def test_a_long_timeline_keeps_its_start_and_end_and_says_so(self):
        rec = _done_recording(self.ch)
        for i in range(10):
            evt = add_recording_event(rec.id, STALL_DETECTED, detail=f'event {i}')
            evt.timestamp = rec.start_time + timedelta(seconds=i)
        db.session.commit()
        out = self.tool('recording_story', {'recording_id': rec.id, 'max_events': 4})
        self.assertEqual([e['detail'] for e in out['events']],
                         ['event 0', 'event 1', 'event 8', 'event 9'])
        self.assertEqual(out['events_left_out'], 6)
        self.assertIn('6 events', out['events_note'])

    def test_a_live_recording_says_when_its_alert_clears_as_the_page_does(self):
        start = datetime.utcnow() - timedelta(minutes=30)
        rec = make_recording(status=REC_STATUS_IN_PROGRESS, channel_id=self.ch.id,
                             start_time=start, stop_time=start + timedelta(hours=2))
        add_recording_event(rec.id, RECORDING_RETRY_SCHEDULED, detail='waiting',
                            extra={'streak': 3}).timestamp = start + timedelta(minutes=5)
        make_segment(rec, self.ch, start + timedelta(minutes=10), start + timedelta(minutes=20),
                     segment_number=2)
        db.session.commit()
        with mock.patch('app.alerts.recording_retrying_alert_open', return_value=True):
            lines = self.tool('recording_story', {'recording_id': rec.id})['what_happened']
        self.assertTrue(any('alert clears by itself' in line for line in lines), lines)

    def test_an_unknown_id_points_at_list_recordings(self):
        result = self.call('recording_story', {'recording_id': 99999})
        self.assertTrue(result['isError'])
        self.assertIn('list_recordings', result['content'][0]['text'])

    def test_recording_id_is_required(self):
        result = self.call('recording_story', {})
        self.assertTrue(result['isError'])
        self.assertIn('recording_id', result['content'][0]['text'])

    def test_an_id_past_what_the_database_stores_is_a_tool_error(self):
        for big in (2 ** 63, -10 ** 30):
            result = self.call('recording_story', {'recording_id': big})
            self.assertTrue(result['isError'], big)
            self.assertIn('out of range', result['content'][0]['text'])


class SupportSummaryTests(_RecordingToolApp):
    """support_summary: the bundle's pieces through its own sanitizer
    (app/support_bundle.py::support_summary)."""

    def setUp(self):
        super().setUp()
        self.log_path = os.path.join(self.t._tmpdir, 'summary.log')
        with open(self.log_path, 'w') as f:
            f.write('2026-01-01 00:00:00,000 [INFO] werkzeug: GET /api/nav-status\n')
            f.write(f'2026-01-01 00:00:01,000 [WARNING] app.accounts: Acme IPTV: could not '
                    f'fetch {PATH_TOKEN_URL} from 8.8.8.8\n')
            f.write('2026-01-01 00:00:02,000 [INFO] app.recorder: Recording 4 started\n')
        cfg = _mcp_cfg()
        cfg['logging'] = {'file': self.log_path}
        self.t.sandbox_config(cfg)

    def test_every_section_by_default(self):
        out = self.tool('support_summary')
        self.assertEqual([k for k in out if k != 'timezone'],
                         ['about', 'readiness', 'settings', 'output_feed', 'log'])
        self.assertIn('app_version', out['about'])
        self.assertEqual(out['about']['redactions']['mode'], 'names included')
        self.assertIn('UTC', out['output_feed']['note'])
        self.assertIsInstance(out['readiness'], str)

    def test_log_is_noise_filtered_scrubbed_and_keeps_real_names(self):
        out = self.tool('support_summary', {'sections': ['log']})
        self.assertEqual(list(out), ['timezone', 'log'])
        log_text = out['log']
        self.assertIn('Recording 4 started', log_text)
        self.assertNotIn('nav-status', log_text)
        self.assertIn('Acme IPTV', log_text)
        self.assertNotIn('Zq9TokenAbc77', log_text)
        self.assertNotIn('8.8.8.8', log_text)
        # The zip's wording names files a tool answer does not have.
        self.assertIn('about.log_clock', log_text)
        self.assertNotIn('meta.json', log_text)

    def test_log_records_caps_the_tail(self):
        out = self.tool('support_summary', {'sections': ['log'], 'log_records': 1})
        self.assertIn('Recording 4 started', out['log'])
        self.assertNotIn('could not fetch', out['log'])

    def test_settings_mask_the_key(self):
        settings = self.tool('support_summary', {'sections': ['settings']})['settings']
        stored = settings['integrations']['mcp']['api_key_hash']
        self.assertNotIn('scrypt', stored)
        self.assertNotIn('pbkdf2', stored)

    def test_a_section_that_fails_is_named_and_the_rest_return(self):
        with mock.patch('app.readiness.evaluate', side_effect=RuntimeError('boom')), \
                self.assertLogs('app.support_bundle', 'ERROR'):
            out = self.tool('support_summary', {'sections': ['readiness', 'log']})
        self.assertIn('boom', out['errors']['readiness'])
        self.assertIn('Recording 4 started', out['log'])

    def test_a_bad_section_names_the_choices(self):
        result = self.call('support_summary', {'sections': ['recordings']})
        self.assertTrue(result['isError'])
        self.assertIn('about', result['content'][0]['text'])

    def test_the_zip_is_unchanged_by_the_seam(self):
        """A characterization of the zip after the seam; tests/test_support_bundle.py is the
        real guard on its contents."""
        import io
        import zipfile
        from app.support_bundle import build_support_bundle
        names = zipfile.ZipFile(io.BytesIO(build_support_bundle())).namelist()
        self.assertIn('meta.json', names)
        self.assertIn('dvr.log', names)
        meta = json.loads(zipfile.ZipFile(io.BytesIO(build_support_bundle())).read('meta.json'))
        self.assertIn('filesystem_check', meta)
        self.assertEqual(meta['redactions']['mode'], 'names pseudonymized')


class _GuideToolApp(_RecordingToolApp):
    """A channel whose stream URL carries a login, and a second account."""

    def setUp(self):
        super().setUp()
        self.ch.stream_url = STREAM_URL
        self.other = make_account(name='Second Provider')
        self.other_ch = make_channel(self.other, name='WXYZ News East')
        db.session.commit()


class SearchGuideTests(_GuideToolApp):
    """search_guide goes through the Channels page's engine (dev/changelog/1813)."""

    def test_programs_with_channel_account_times_and_a_link(self):
        self.t.sandbox_config({**_mcp_cfg(), 'display': {'timezone': 'America/Chicago'}})
        start = (datetime.utcnow() + timedelta(hours=2)).replace(second=0, microsecond=0)
        make_epg_entry(self.ch, title='Rangers at Bruins', start_time=start,
                       description='Hockey night')
        make_epg_entry(self.ch, title='Cooking Today', start_time=start + timedelta(hours=1))
        db.session.commit()
        out = self.tool('search_guide', {'query': 'rangers'})
        self.assertEqual(out['timezone'], 'America/Chicago')
        self.assertEqual((out['total'], out['count'], out['has_more']), (1, 1, False))
        row = out['programs'][0]
        self.assertEqual((row['title'], row['channel'], row['account']),
                         ('Rangers at Bruins', 'WXYZ News', 'Acme IPTV'))
        self.assertTrue(row['start'].endswith(('-06:00', '-05:00')), row['start'])
        self.assertEqual(datetime.fromisoformat(row['start']),
                         start.replace(tzinfo=timezone.utc))
        self.assertIn('/channels?', out['open_in_channelbin'])
        self.assertIn('q=rangers', out['open_in_channelbin'])

    def test_a_time_window_in_the_users_zone(self):
        self.t.sandbox_config({**_mcp_cfg(), 'display': {'timezone': 'America/Chicago'}})
        # 2099-01-15 18:00 UTC is 12:00 in Chicago.
        make_epg_entry(self.ch, title='Noon Show', start_time=datetime(2099, 1, 15, 18, 0))
        make_epg_entry(self.ch, title='Evening Show', start_time=datetime(2099, 1, 16, 1, 0))
        db.session.commit()
        out = self.tool('search_guide', {'since': '2099-01-15T11:30',
                                         'until': '2099-01-15T12:30'})
        self.assertEqual([r['title'] for r in out['programs']], ['Noon Show'])
        self.assertEqual(out['programs'][0]['start'], '2099-01-15T12:00:00-06:00')

    def test_on_now(self):
        make_epg_entry(self.ch, title='Airing Now', offset_minutes=-10)
        make_epg_entry(self.ch, title='Later On', offset_minutes=120)
        db.session.commit()
        out = self.tool('search_guide', {'when': ['on_now']})
        self.assertEqual([r['title'] for r in out['programs']], ['Airing Now'])
        self.assertTrue(out['programs'][0]['on_now'])

    def test_channels_by_name_and_an_account_filter(self):
        out = self.tool('search_guide', {'query': 'wxyz', 'looking_for': 'channels'})
        self.assertEqual(sorted(r['name'] for r in out['channels']),
                         ['WXYZ News', 'WXYZ News East'])
        only = self.tool('search_guide', {'query': 'wxyz', 'looking_for': 'channels',
                                          'account': 'second provider'})
        self.assertEqual([r['name'] for r in only['channels']], ['WXYZ News East'])
        self.assertEqual(only['channels'][0]['account'], 'Second Provider')

    def test_channels_keeps_group_rows(self):
        """A group row the engine counted in the total comes back, apart from the channels."""
        make_group(name='WXYZ Group', members=[self.ch, self.other_ch])
        db.session.commit()
        out = self.tool('search_guide', {'query': 'wxyz', 'looking_for': 'channels'})
        self.assertEqual([g['name'] for g in out['groups']], ['WXYZ Group'])
        self.assertEqual(out['count'], len(out['channels']) + len(out['groups']))
        self.assertEqual(out['total'], out['count'])

    def test_paging(self):
        for i in range(3):
            make_epg_entry(self.ch, title=f'Match {i}', offset_minutes=60 * (i + 1))
        db.session.commit()
        first = self.tool('search_guide', {'query': 'match', 'limit': 2})
        self.assertEqual((first['total'], first['count'], first['has_more']), (3, 2, True))
        last = self.tool('search_guide', {'query': 'match', 'limit': 2, 'page': 2})
        self.assertEqual((last['count'], last['has_more']), (1, False))

    def test_bad_arguments_name_themselves(self):
        for args, word in (({'looking_for': 'shows'}, 'looking_for'),
                           ({'when': ['tonight']}, 'when'),
                           ({'looking_for': 'channels', 'when': ['today']}, 'programs only'),
                           ({'account': 'Nobody'}, 'Acme IPTV'),
                           ({'since': 'tomorrow night'}, 'since'),
                           ({'when': ['tomorrow'], 'since': '2099-01-15T20:00'}, 'not both')):
            result = self.call('search_guide', args)
            self.assertTrue(result['isError'], args)
            self.assertIn(word, result['content'][0]['text'])

    def test_a_search_that_could_not_run_says_why(self):
        """The route core's 503 sentence reaches the AI app as the tool's error, never as an
        empty answer it would read as "nothing on"."""
        with mock.patch('app.routes.channel_search.row_search',
                        return_value=({'error': 'Search timed out after 15s.'}, 503)):
            result = self.call('search_guide', {'query': 'news'})
        self.assertTrue(result['isError'])
        # The route's own sentence, not the generic answer for a tool that broke.
        self.assertEqual(result['content'][0]['text'], 'Search timed out after 15s.')

    def test_no_stream_url_leaves(self):
        make_epg_entry(self.ch, title='Late News', offset_minutes=30)
        db.session.commit()
        for args in ({'query': 'news'}, {'query': 'wxyz', 'looking_for': 'channels'}):
            text = json.dumps(self.call('search_guide', args))
            self.assertIn('WXYZ News', text)
            for secret in ('s3cretpw', 'stream.example', 'example.test/live'):
                self.assertNotIn(secret, text, args)


class ChannelHealthTests(_GuideToolApp):
    """channel_health hands the AI app how a check failed, not just that it did
    (dev/changelog/1813)."""

    def _check(self, channel, **kw):
        kw.setdefault('test_started_at', datetime.utcnow() - timedelta(hours=1))
        test = make_channel_test(channel, all_null=False, **kw)
        db.session.commit()
        return test

    def test_how_each_check_failed(self):
        refused = make_channel(self.acc, name='Sports One')
        offline = make_channel(self.acc, name='Sports Two')
        played = make_channel(self.acc, name='Sports Three')
        make_channel(self.acc, name='Sports Four')
        refused.health_score, played.health_score = 12.0, 91.0
        self._check(refused, connected=False, error_detail=(
            f'No data received after 2 connection attempts: Connection failed - ffmpeg exited '
            f'with error: {STREAM_URL}: Server returned 403 Forbidden (exit code 1)'))
        self._check(offline, connected=False, error_detail=(
            'Provider placeholder clip: this URL serves a finite 600s file, not a live '
            'stream'))
        self._check(played, status='COMPLETED', connected=True, resolution='1280x720', fps=30.0)
        out = self.tool('channel_health', {'channel': 'sports'})
        by_name = {c['name']: c for c in out['channels']}
        self.assertEqual(by_name['Sports One']['latest_check']['outcome'], 'refused')
        self.assertEqual(by_name['Sports One']['latest_check']['result'], 'FAIL')
        self.assertEqual(by_name['Sports Two']['latest_check']['outcome'], 'offline_clip')
        self.assertEqual(by_name['Sports Three']['latest_check']['outcome'], 'played')
        self.assertEqual(by_name['Sports Three']['latest_check']['result'], 'PASS')
        self.assertEqual(by_name['Sports Three']['health_band'], 'Great')
        self.assertIsNone(by_name['Sports Four']['latest_check'])
        self.assertIsNone(by_name['Sports Four']['health_score'])
        self.assertEqual(by_name['Sports Four']['health_band'], 'Never tested')
        detail = by_name['Sports One']['latest_check']['detail']
        self.assertIn('403 Forbidden', detail)
        self.assertNotIn('s3cretpw', json.dumps(out))

    def test_a_group_row_names_its_serving_member(self):
        make_group(name='WXYZ Group', members=[self.ch, self.other_ch])
        db.session.commit()
        out = self.tool('channel_health', {'channel': 'wxyz'})
        self.assertEqual([g['name'] for g in out['groups']], ['WXYZ Group'])
        self.assertEqual(out['groups'][0]['members'], 2)

    def test_channel_is_required(self):
        result = self.call('channel_health', {})
        self.assertTrue(result['isError'])
        self.assertIn('channel', result['content'][0]['text'])

    def test_queries_do_not_grow_with_the_rows(self):
        from tests.support.iocount import IOCounter, all_engines

        def count():
            with IOCounter(all_engines()) as c:
                self.call('channel_health', {'channel': 'probe', 'limit': 50})
            return c.queries

        for i in range(2):
            self._check(make_channel(self.acc, name=f'Probe {i}'), connected=False)
        db.session.remove()
        # The first search fills channel_search's tag-to-channels cache with one query.
        count()
        db.session.remove()
        small = count()
        for i in range(15):
            acc = make_account(name=f'Probe Provider {i}')
            self._check(make_channel(acc, name=f'Probe X{i}'), connected=False)
        db.session.remove()
        self.assertEqual(count(), small)


class StoredOutcomeTests(unittest.TestCase):
    """stream_check.stored_outcome() reads a stored test's kind of failure (dev/changelog/1813)."""

    def _test(self, **kw):
        from types import SimpleNamespace
        kw.setdefault('status', 'FAILED')
        kw.setdefault('connected', False)
        kw.setdefault('error_detail', None)
        return SimpleNamespace(**kw)

    def test_outcomes(self):
        from app.stream_check import stored_outcome
        cases = (
            (self._test(), 'no_data'),
            (self._test(error_detail='ffmpeg exited with error: Server returned 404 Not Found'),
             'not_found'),
            (self._test(error_detail='x; Provider placeholder clip: this URL serves'),
             'offline_clip'),
            (self._test(status='CANCELLED'), 'interrupted'),
            (self._test(status='COMPLETED', connected=True, error_detail='Low bitrate'),
             'played'),
            (None, 'not_run'),
        )
        for test, want in cases:
            self.assertEqual(stored_outcome(test), want, test)


class AccountStatusTests(_GuideToolApp):
    """account_status (dev/changelog/1813)."""

    def test_sync_error_masked_stream_check_and_block(self):
        from app import account_blocks
        from app.database import AccountStreamCheck, STREAM_CHECK_DONE
        from app.stream_check import VERDICT_LOGIN_REFUSED
        self.acc.status = 'ERROR'
        self.acc.last_error = f'Could not fetch {PATH_TOKEN_URL}: 401'
        self.acc.last_sync_at = datetime(2026, 1, 15, 18, 0)
        db.session.add(AccountStreamCheck(
            account_id=self.acc.id, trigger='manual', status=STREAM_CHECK_DONE,
            verdict='works', finished_at=datetime(2026, 1, 1)))
        db.session.add(AccountStreamCheck(
            account_id=self.acc.id, trigger='manual', status=STREAM_CHECK_DONE,
            verdict=VERDICT_LOGIN_REFUSED, finished_at=datetime(2026, 1, 15, 18, 5),
            results=json.dumps([{'channel_id': self.ch.id, 'name': 'WXYZ News',
                                 'outcome': 'refused', 'detail': f'{STREAM_URL}: 401'}])))
        db.session.commit()
        account_blocks.add_account_block(self.acc.id, datetime.utcnow() + timedelta(hours=2))
        self.t.sandbox_config({**_mcp_cfg(), 'display': {'timezone': 'America/Chicago'}})
        out = self.tool('account_status')
        self.assertEqual(out['all_accounts'], {'total': 2, 'sync_ok': 1, 'sync_failed': 1})
        acme = next(a for a in out['accounts'] if a['name'] == 'Acme IPTV')
        self.assertEqual(acme['sync_status'], 'ERROR')
        self.assertEqual(acme['last_sync'], '2026-01-15T12:00:00-06:00')
        self.assertIn('401', acme['last_sync_error'])
        check = acme['stream_check']
        self.assertEqual(check['verdict'], VERDICT_LOGIN_REFUSED)
        self.assertIn('refused the login', check['headline'])
        self.assertEqual(check['channels'][0]['outcome'], 'refused')
        self.assertEqual(len(acme['kept_off_by_user']), 1)
        block = acme['kept_off_by_user'][0]
        self.assertTrue(block['now'])
        self.assertTrue(block['until'].endswith(('-06:00', '-05:00')), block['until'])
        self.assertIn('last_7_days', acme)
        text = json.dumps(out)
        for secret in ('Zq9TokenAbc77', 's3cretpw'):
            self.assertNotIn(secret, text)

    def test_queries_do_not_grow_with_the_accounts(self):
        from app import kept_facts
        from app.database import AccountStreamCheck, STREAM_CHECK_DONE
        from tests.support.iocount import IOCounter, all_engines

        def count():
            # Like with like: a count kept from the call before (app/kept_facts.py) is one
            # statement fewer, and new accounts are a new count.
            kept_facts.reset_for_tests()
            with IOCounter(all_engines()) as c:
                self.call('account_status')
            return c.queries

        def seed(n, start):
            for i in range(n):
                acc = make_account(name=f'Scale Provider {start + i}')
                db.session.add(AccountStreamCheck(account_id=acc.id, trigger='manual',
                                                  status=STREAM_CHECK_DONE, verdict='works'))
            db.session.commit()

        seed(1, 0)
        count()
        db.session.remove()
        small = count()
        seed(12, 1)
        db.session.remove()
        self.assertEqual(count(), small)

    def test_one_account_by_name(self):
        out = self.tool('account_status', {'account': 'Second Provider'})
        self.assertEqual([a['name'] for a in out['accounts']], ['Second Provider'])
        self.assertIsNone(out['accounts'][0]['stream_check'])
        self.assertEqual(out['all_accounts']['total'], 2)


class EpgFindingsTests(_GuideToolApp):
    """epg_findings (dev/changelog/1813)."""

    def test_stored_findings_in_words_and_one_channels_guide(self):
        from app.database import EpgFinding, EPG_FINDING_NAME_MATCHES
        source = make_epg_source(self.acc, name='Main Guide')
        db.session.add(EpgFinding(account_id=self.acc.id, source_id=source.id,
                                  kind=EPG_FINDING_NAME_MATCHES, count=7,
                                  detail=json.dumps({'guided': 0, 'disagree': 0}),
                                  found_at=datetime(2026, 1, 15, 18, 0)))
        make_epg_entry(self.ch, title='Soon', offset_minutes=30)
        db.session.commit()
        out = self.tool('epg_findings', {'channel_id': self.ch.id})
        self.assertEqual([a['account'] for a in out['accounts']], ['Acme IPTV'])
        finding = out['accounts'][0]['findings'][0]
        self.assertEqual((finding['source'], finding['kind']), ('Main Guide',
                                                                 EPG_FINDING_NAME_MATCHES))
        self.assertIn('7 channels with no guide', finding['finding'])
        channel = out['channel']
        self.assertEqual((channel['name'], channel['listings_next_24_hours']), ('WXYZ News', 1))
        self.assertEqual([s['source'] for s in channel['sources']], ['Main Guide'])

    def test_every_account_without_arguments(self):
        out = self.tool('epg_findings')
        self.assertEqual(sorted(a['account'] for a in out['accounts']),
                         ['Acme IPTV', 'Second Provider'])
        self.assertTrue(all(a['findings'] == [] for a in out['accounts']))

    def test_an_unknown_channel_points_at_search(self):
        result = self.call('epg_findings', {'channel_id': 999999})
        self.assertTrue(result['isError'])
        self.assertIn('search_guide', result['content'][0]['text'])

    def test_a_channel_id_past_what_the_database_stores_is_a_tool_error(self):
        for big in (2 ** 63, -10 ** 30):
            result = self.call('epg_findings', {'channel_id': big})
            self.assertTrue(result['isError'], big)
            self.assertIn('out of range', result['content'][0]['text'])


class RecentLogTests(_RecordingToolApp):
    """recent_log reads dvr.log through the support bundle's sanitizer
    (support_bundle.log_records(), dev/changelog/1813)."""

    def setUp(self):
        super().setUp()
        self.log_path = os.path.join(self.t._tmpdir, 'recent.log')
        lines = [
            '2026-01-15 03:00:00,000 [INFO] werkzeug: GET /api/nav-status',
            '2026-01-15 03:00:01,000 [INFO] app.scheduler: Guide refresh started',
            f'2026-01-15 03:00:02,000 [WARNING] app.accounts: Acme IPTV: could not fetch '
            f'{PATH_TOKEN_URL}',
            '2026-01-15 03:00:03,000 [ERROR] app.recorder: Recording 4 failed',
            'Traceback (most recent call last):',
            '  RuntimeError: boom',
            '2026-01-15 04:00:00,000 [INFO] app.recorder: Recording 5 started',
        ]
        with open(self.log_path, 'w') as f:
            f.write('\n'.join(lines) + '\n')
        cfg = _mcp_cfg()
        cfg['logging'] = {'file': self.log_path}
        self.t.sandbox_config(cfg)

    def test_records_oldest_first_noise_dropped_urls_cut(self):
        out = self.tool('recent_log')
        self.assertEqual([r['source'] for r in out['records']],
                         ['app.scheduler', 'app.accounts', 'app.recorder', 'app.recorder'])
        self.assertIn('RuntimeError: boom', out['records'][2]['message'])
        text = json.dumps(out)
        self.assertNotIn('Zq9TokenAbc77', text)
        self.assertNotIn('nav-status', text)
        self.assertIn('Acme IPTV', text)

    def test_level_source_and_contains(self):
        self.assertEqual([r['level'] for r in self.tool('recent_log',
                                                         {'min_level': 'WARNING'})['records']],
                         ['WARNING', 'ERROR'])
        self.assertEqual(len(self.tool('recent_log', {'source': 'app.recorder'})['records']), 2)
        self.assertEqual(len(self.tool('recent_log', {'contains': 'GUIDE REFRESH'})['records']),
                         1)

    def test_contains_cannot_find_what_was_scrubbed(self):
        """A search for a secret the sanitizer removed matches nothing, so the AI app cannot
        use the search to confirm one."""
        self.assertEqual(self.tool('recent_log', {'contains': 'Zq9TokenAbc77'})['matched'], 0)

    def test_times_in_the_users_zone_and_a_window(self):
        """dvr.log is stamped in the process's local clock; the tool converts it."""
        with mock.patch.dict(os.environ, {'TZ': 'UTC'}):
            import time
            time.tzset()
            self.addCleanup(time.tzset)
            self.t.sandbox_config({**_mcp_cfg(), 'logging': {'file': self.log_path},
                                   'display': {'timezone': 'America/Chicago'}})
            out = self.tool('recent_log', {'since': '2026-01-14T21:30',
                                           'until': '2026-01-14T22:30'})
        # 04:00 UTC is 22:00 the day before in Chicago.
        self.assertEqual([r['message'] for r in out['records']], ['Recording 5 started'])
        self.assertEqual(out['records'][0]['time'], '2026-01-14T22:00:00-06:00')

    def test_a_cap_says_how_many_matched(self):
        out = self.tool('recent_log', {'limit': 1})
        self.assertEqual((out['count'], out['matched']), (1, 4))
        self.assertEqual(out['records'][0]['message'], 'Recording 5 started')
        self.assertIn('4 records matched', out['note'])

    def test_no_log_file_says_so(self):
        self.t.sandbox_config({**_mcp_cfg(), 'logging': {'file': ''}})
        out = self.tool('recent_log')
        self.assertIn('logging.file is unset', out['problem'])

    def test_a_bad_level_names_the_choices(self):
        result = self.call('recent_log', {'min_level': 'LOUD'})
        self.assertTrue(result['isError'])
        self.assertIn('WARNING', result['content'][0]['text'])


if __name__ == '__main__':
    unittest.main()
