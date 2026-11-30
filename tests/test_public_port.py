"""One public port for every service, each switched public on its own (app/public_listener.py,
dev/changelog/1816).

What these hold: the old integrations.output_feed keys move to the `public` section and a
working setup keeps answering; opening the port makes nothing public by itself; each service
answers there only while its own switch is on, read per request; the MCP route on the public
port locks an address out after wrong keys, and only there; the readiness check owns the port's
own state; and the AI MCP page tells a person how to reach the server from outside. The IPTV
output's own behavior on the port is tests/test_public_listener.py.
"""
import json
import os
import tempfile
import unittest
from unittest import mock

from werkzeug.security import generate_password_hash
from werkzeug.test import Client

from app import config as config_mod
from app import database as dbm
from app import proxy_trust, public_listener, readiness
from app.output_feed import OWN_LOGO_PATH
from app.public_listener import PublicOnly
from app.routes import ai_mcp
from tests.support.app import make_test_app
from tests.support.output_feed import PASS, USER, add_login

KEY = 'a-generated-mcp-key'
FEED_PATH = f'/player_api.php?username={USER}&password={PASS}'
SERVING = {'state': 'serving', 'host': '0.0.0.0', 'port': 38517, 'error': ''}


def cfg(*, feed_public=False, mcp_public=False, port=38517, url='', mcp_on=True):
    """The IPTV output and the MCP server both on, a public port, and each service's switch."""
    return {
        'public': {'port': port, 'url': url},
        'integrations': {
            'output_feed': {'enabled': True, 'public': feed_public},
            'mcp': {'enabled': mcp_on, 'api_key_hash': generate_password_hash(KEY),
                    'api_key_scope': 'read', 'public': mcp_public},
        },
    }


def _migrate(raw: dict) -> dict:
    return config_mod._cfg_m012_one_public_port(json.loads(json.dumps(raw)))


class MigrationTests(unittest.TestCase):
    OLD = {'integrations': {'output_feed': {
        'enabled': True, 'public_port': 38517, 'public_host': '10.0.0.5',
        'public_behind_proxy': True, 'public_url': 'https://tv.example.com'}}}

    def test_the_four_keys_move_and_the_output_stays_public(self):
        out = _migrate(self.OLD)
        self.assertEqual(out['public'], {'port': 38517, 'host': '10.0.0.5', 'behind_proxy': True,
                                         'url': 'https://tv.example.com'})
        feed = out['integrations']['output_feed']
        for old in ('public_port', 'public_host', 'public_behind_proxy', 'public_url'):
            self.assertNotIn(old, feed)
        self.assertIs(feed['public'], True)

    def test_no_port_set_switches_nothing_public(self):
        out = _migrate({'integrations': {'output_feed': {'public_port': 0,
                                                         'public_url': 'https://tv.example.com'}}})
        self.assertEqual(out['public'], {'port': 0, 'url': 'https://tv.example.com'})
        self.assertNotIn('public', out.get('integrations', {}).get('output_feed', {}))

    def test_a_value_already_under_a_new_key_wins(self):
        raw = json.loads(json.dumps(self.OLD))
        raw['public'] = {'port': 40001}
        raw['integrations']['output_feed']['public'] = False
        out = _migrate(raw)
        self.assertEqual(out['public']['port'], 40001)
        self.assertEqual(out['public']['host'], '10.0.0.5')
        self.assertIs(out['integrations']['output_feed']['public'], False)

    def test_a_section_left_empty_is_put_back_for_the_switch(self):
        """The pop drops a map it empties; the switch still lands under integrations.output_feed."""
        out = _migrate({'integrations': {'output_feed': {'public_port': 38517}}})
        self.assertEqual(out['public'], {'port': 38517})
        self.assertIs(out['integrations']['output_feed']['public'], True)

    def test_nothing_to_move_is_left_alone(self):
        raw = {'integrations': {'output_feed': {'enabled': True}}}
        self.assertEqual(_migrate(raw), raw)
        self.assertEqual(_migrate({'flask': {'port': 5000}}), {'flask': {'port': 5000}})

    def test_it_runs_on_the_file_and_keeps_its_comments(self):
        fd, path = tempfile.mkstemp(suffix='.yaml')
        os.close(fd)
        self.addCleanup(os.unlink, path)
        orig = config_mod._CONFIG_PATH
        config_mod._CONFIG_PATH = path
        config_mod._yaml_cache = None

        def restore():
            config_mod._CONFIG_PATH = orig
            config_mod._yaml_cache = None
        self.addCleanup(restore)
        with open(path, 'w') as f:  # direct-config-write: seeding a sandbox file
            f.write('config_version: 11\nflask:\n  port: 5000  # the web UI\n'
                    'integrations:\n  output_feed:\n    enabled: true\n'
                    '    public_port: 38517  # my proxy points here\n')
        config_mod._yaml_cache = None
        with tempfile.TemporaryDirectory() as backups:
            config_mod.migrate_config(config_overrides={'config_backup': {'backup_dir': backups}})
        loaded = config_mod.load_config()
        self.assertEqual(public_listener.public_port(loaded), 38517)
        self.assertTrue(public_listener.service_public(loaded, public_listener.SERVICE_OUTPUT_FEED))
        self.assertFalse(public_listener.service_public(loaded, public_listener.SERVICE_MCP))
        self.assertEqual(loaded['config_version'], config_mod.CURRENT_CONFIG_VERSION)
        with open(path) as f:  # direct-config-read: asserting on the bytes the migration wrote
            text = f.read()
        self.assertIn('# the web UI', text)
        self.assertNotIn('public_port', text)

    def test_it_is_migration_12_and_only_the_port_needs_a_restart(self):
        by_version = {m[0]: m[2] for m in config_mod.CONFIG_MIGRATIONS}
        self.assertIs(by_version[12], config_mod._cfg_m012_one_public_port)
        for key in ('public.port', 'public.host', 'public.behind_proxy'):
            self.assertIn(key, config_mod.RESTART_REQUIRED_KEYS)
        for key in ('public.url', 'integrations.output_feed.public', 'integrations.mcp.public'):
            self.assertNotIn(key, config_mod.RESTART_REQUIRED_KEYS)
        for old in ('integrations.output_feed.public_port', 'integrations.output_feed.public_host',
                    'integrations.output_feed.public_behind_proxy'):
            self.assertNotIn(old, config_mod.RESTART_REQUIRED_KEYS)

    def test_every_service_starts_off(self):
        integrations = config_mod._DEFAULTS['integrations']
        for service in public_listener.SERVICES:
            self.assertIs(integrations[service]['public'], False, service)
        self.assertEqual(config_mod._DEFAULTS['public']['port'], 0)


class _PortCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.public = Client(PublicOnly(self.t.app))
        add_login(USER, PASS)

    def mcp(self, client=None, key=KEY, method='tools/list'):
        headers = {'Accept': 'application/json, text/event-stream',
                   'Content-Type': 'application/json', 'Mcp-Protocol-Version': '2025-11-25'}
        if key is not None:
            headers['Authorization'] = f'Bearer {key}'
        return (client or self.public).post('/api/mcp', headers=headers,
                                            data=json.dumps({'jsonrpc': '2.0', 'id': 1,
                                                             'method': method}))


class EachServiceOnItsOwnTests(_PortCase):
    def test_the_port_alone_makes_nothing_public(self):
        self.t.sandbox_config(cfg())
        self.assertEqual(self.public.get(FEED_PATH).status_code, 404)
        self.assertEqual(self.mcp().status_code, 404)
        self.assertEqual(self.public.get(OWN_LOGO_PATH).status_code, 404)
        # Both still answer on the web UI's port.
        self.assertEqual(self.t.client.get(FEED_PATH).status_code, 200)
        self.assertEqual(self.mcp(self.t.client).status_code, 200)

    def test_the_output_alone(self):
        self.t.sandbox_config(cfg(feed_public=True))
        self.assertEqual(self.public.get(FEED_PATH).status_code, 200)
        self.assertEqual(self.public.get(OWN_LOGO_PATH).status_code, 200)
        self.assertEqual(self.mcp().status_code, 404)

    def test_the_mcp_server_alone(self):
        self.t.sandbox_config(cfg(mcp_public=True))
        self.assertEqual(self.public.get(FEED_PATH).status_code, 404)
        self.assertEqual(self.public.get(OWN_LOGO_PATH).status_code, 404)
        resp = self.mcp()
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertIn('tools', resp.get_json()['result'])
        self.assertEqual(self.mcp(key='wrong').status_code, 401)
        # Its page, the rest of the API and the web UI never answer there.
        for path in ('/ai-mcp', '/api/alerts', '/settings', '/'):
            self.assertEqual(self.public.get(path).status_code, 404, path)

    def test_a_switch_takes_effect_without_a_restart(self):
        self.t.sandbox_config(cfg(mcp_public=True))
        self.assertEqual(self.mcp().status_code, 200)
        self.t.sandbox_config(cfg())
        self.assertEqual(self.mcp().status_code, 404)

    def test_a_public_service_that_is_off_is_still_the_services_own_404(self):
        """Switched public, the request passes the port's allowlist (whose 404 is a bare
        "Not found") and the MCP blueprint's own off switch refuses it."""
        self.t.sandbox_config(cfg(mcp_public=True, mcp_on=False))
        resp = self.mcp()
        self.assertEqual(resp.status_code, 404)
        self.assertNotEqual(resp.get_data(), b'Not found\n')
        self.t.sandbox_config(cfg(mcp_on=False))
        self.assertEqual(self.mcp().get_data(), b'Not found\n')

    def test_only_a_real_yes_switches_a_service_public(self):
        """YAML 1.2 reads `public: no` as the string 'no'."""
        for value in ('no', 'off', 'false', 'yes', 1):
            config = cfg()
            config['integrations']['mcp']['public'] = value
            self.t.sandbox_config(config)
            self.assertEqual(self.mcp().get_data(), b'Not found\n', value)

    def test_an_unknown_service_is_refused(self):
        with self.assertRaises(ValueError):
            public_listener.service_public({}, 'home_assistant')


class McpLockoutTests(_PortCase):
    def setUp(self):
        super().setUp()
        self.t.sandbox_config(cfg(mcp_public=True))

    def history(self):
        return {(r.detail, r.count) for r in dbm.McpEvent.query.filter_by(
            kind=dbm.MCP_REFUSED_KEY).all()}

    def test_too_many_wrong_keys_lock_the_address_out_right_key_included(self):
        for _ in range(ai_mcp.KEY_MAX_FAILURES - 1):
            self.assertEqual(self.mcp(key='wrong').status_code, 401)
        self.assertEqual(self.mcp().status_code, 200)
        with self.assertLogs('app.routes.ai_mcp', 'WARNING') as logs:
            self.mcp(key='wrong')
        self.assertIn('locked out of the public port', logs.output[0])
        resp = self.mcp()
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json()['error']['message'], 'Invalid or missing API key.')
        self.assertIn((ai_mcp.LOCKED_OUT, 1), self.history())
        self.assertIn(('Wrong key', ai_mcp.KEY_MAX_FAILURES), self.history())

    def test_the_web_uis_port_never_locks_out(self):
        for _ in range(ai_mcp.KEY_MAX_FAILURES + 2):
            self.assertEqual(self.mcp(self.t.client, key='wrong').status_code, 401)
        self.assertEqual(self.mcp(self.t.client).status_code, 200)
        self.assertEqual(ai_mcp.key_failures.locked_out(), [])

    def test_a_lockout_on_the_public_port_does_not_reach_the_web_uis(self):
        for _ in range(ai_mcp.KEY_MAX_FAILURES):
            self.mcp(key='wrong')
        self.assertEqual(self.mcp().status_code, 401)
        self.assertEqual(self.mcp(self.t.client).status_code, 200)

    def test_the_history_explains_a_lockout(self):
        from app import mcp_history
        for _ in range(ai_mcp.KEY_MAX_FAILURES + 1):
            self.mcp(key='wrong')
        row = dbm.McpEvent.query.filter_by(detail=ai_mcp.LOCKED_OUT).one()
        line = mcp_history.describe(row)
        self.assertEqual(line['what'], 'Locked out')
        self.assertIn('too many wrong keys on the public port', line['detail'])


class ReadinessTests(_PortCase):
    def check(self, status, config, behind_proxy=True):
        self.t.sandbox_config(config)
        self.t.app.config[proxy_trust.CONFIG_KEY] = proxy_trust.Policy(public=behind_proxy)
        self.addCleanup(self.t.app.config.pop, proxy_trust.CONFIG_KEY, None)
        with mock.patch.object(public_listener, 'status', return_value=status):
            return readiness._check_public_port(readiness.Context())

    def test_off_is_nothing_to_check(self):
        r = self.check({'state': 'off', 'host': '', 'port': 0, 'error': ''}, cfg(port=0))
        self.assertEqual(r.status, readiness.NOTHING)

    def test_a_port_that_could_not_open_is_a_problem(self):
        r = self.check({'state': 'failed', 'host': '0.0.0.0', 'port': 38517,
                        'error': 'Address already in use'}, cfg(mcp_public=True))
        self.assertEqual(r.status, readiness.PROBLEM)
        self.assertIn('Address already in use', r.found)
        self.assertIn('the MCP server', r.found)

    def test_a_port_set_but_not_open_waits_for_a_restart(self):
        r = self.check({'state': 'off', 'host': '', 'port': 0, 'error': ''}, cfg())
        self.assertEqual(r.status, readiness.ATTENTION)
        self.assertIn('Restart', r.found)

    def test_an_open_port_with_no_service_says_so(self):
        r = self.check(SERVING, cfg(url='https://tv.example.com'))
        self.assertEqual(r.status, readiness.ATTENTION)
        self.assertIn('no service is switched to answer on it', r.found)

    def test_the_proxy_must_be_declared(self):
        r = self.check(SERVING, cfg(feed_public=True, url='https://tv.example.com'),
                       behind_proxy=False)
        self.assertEqual(r.status, readiness.PROBLEM)
        self.assertIn('The public port is behind a reverse proxy', r.found)

    def test_the_outside_address_must_be_set(self):
        r = self.check(SERVING, cfg(feed_public=True))
        self.assertEqual(r.status, readiness.ATTENTION)
        self.assertIn('address people outside your network use is not set', r.found)

    def test_ready_names_what_answers_and_where(self):
        r = self.check(SERVING, cfg(feed_public=True, mcp_public=True, mcp_on=False,
                                    url='https://tv.example.com'))
        self.assertEqual(r.status, readiness.READY)
        self.assertIn('answers the IPTV output and the MCP server', r.found)
        self.assertIn('https://tv.example.com', r.found)
        self.assertIn('The MCP server is switched public but turned off', r.found)

    def test_the_mcp_lockout_has_the_iptv_outputs_numbers(self):
        """The README and the Settings help say the two lockouts are the same ladder."""
        from app import output_feed
        self.assertEqual(ai_mcp.KEY_MAX_FAILURES, output_feed.LOGIN_MAX_FAILURES)
        self.assertEqual(ai_mcp.KEY_LOCKOUT_WINDOW, output_feed.LOGIN_LOCKOUT_WINDOW)
        self.assertEqual(ai_mcp.key_failures.steps, output_feed.login_failures.steps)

    def test_it_is_registered_behind_a_capability(self):
        self.assertIn('public_port', readiness.CHECKS_BY_ID)
        self.assertTrue(any('public_port' in cap.needs for cap in readiness.CAPABILITIES))


class PagesTests(_PortCase):
    def page(self, config, status=SERVING):
        self.t.sandbox_config(config)
        with mock.patch.object(public_listener, 'status', return_value=status):
            return self.t.client.get('/ai-mcp').get_data(as_text=True)

    def test_the_ai_mcp_page_hands_out_the_outside_address(self):
        page = self.page(cfg(mcp_public=True, url='https://tv.example.com/'))
        self.assertIn('id="ai-outside"', page)
        self.assertIn('https://tv.example.com/api/mcp', page)
        self.assertIn(f'sends {ai_mcp.KEY_MAX_FAILURES} wrong keys there', page)

    def test_the_ai_mcp_page_says_each_other_case(self):
        self.assertIn('switch on "The MCP server answers on it"', self.page(cfg()))
        self.assertIn('the address people outside your network use is not set',
                      self.page(cfg(mcp_public=True)))
        self.assertIn('no public port is set',
                      self.page(cfg(mcp_public=True, port=0),
                                {'state': 'off', 'host': '', 'port': 0, 'error': ''}))
        self.assertIn('once ChannelBin is restarted',
                      self.page(cfg(mcp_public=True),
                                {'state': 'off', 'host': '', 'port': 0, 'error': ''}))
        self.assertIn('could not be opened',
                      self.page(cfg(mcp_public=True),
                                {'state': 'failed', 'host': '0.0.0.0', 'port': 38517,
                                 'error': 'Address already in use'}))

    def test_every_outside_state_has_its_own_branch(self):
        from app.routes import ai_mcp_page
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            'templates', 'ai_mcp.html')
        with open(path, encoding='utf-8') as fh:
            text = fh.read()
        for state in ai_mcp_page.OUTSIDE_STATES:
            self.assertIn(f'outside.say == os.{state.replace("-", "_")}', text, state)

    def test_settings_has_the_port_and_both_switches(self):
        page = self.t.client.get('/settings').get_data(as_text=True)
        for path in ('public.port', 'public.behind_proxy', 'public.url',
                     'integrations.output_feed.public', 'integrations.mcp.public'):
            self.assertIn(f'data-setting-path="{path}"', page, path)
        for old in ('integrations.output_feed.public_port',
                    'integrations.output_feed.public_behind_proxy',
                    'integrations.output_feed.public_url'):
            self.assertNotIn(old, page)


if __name__ == '__main__':
    unittest.main()
