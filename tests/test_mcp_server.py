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
from app.database import (
    CANCEL_DURING_CAPTURE, DIAGNOSTICS, FAILURE_DEAD_STREAM_DETECTED, REC_STATUS_ABORTED,
    REC_STATUS_COMPLETED, REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED,
    RECORDING_RETRY_SCHEDULED, CAPTURE_COMPLETE, SEGMENT_STARTED,
    RESTART_ATTEMPTED, STALL_DETECTED, Alert, add_recording_event,
)
from tests.support.app import make_test_app
from tests.support.csrf import csrf_token
from tests.support.seed import (
    make_account, make_channel, make_group, make_recording, make_segment,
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
        self.assertEqual([t['name'] for t in tools],
                         ['alerts', 'list_recordings', 'recording_story', 'support_summary'])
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
                         ('ABORTED', 'CANCELLED', CANCEL_DURING_CAPTURE))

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


if __name__ == '__main__':
    unittest.main()
