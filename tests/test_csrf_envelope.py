"""Tier 2 - CSRF coverage + JSON error envelope (dev/changelog/268, chunk 5).

Two app-wide contracts from CLAUDE.md:

  * Every state-changing route (POST/PUT/DELETE/PATCH) is CSRF-protected app-wide; a
    request with no token must be rejected before the view body runs - never 200, never
    500. This is a mechanical sweep over the whole url_map (the same never-executed-path
    philosophy as the GET smoke sweep), so a newly added mutating route that somehow
    escaped protection would trip it.
  * A rejected JSON/`/api/` request comes back as the `{'error': ...}` envelope with a
    400, not an HTML error page (app/__init__.py _handle_csrf_error).
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402

_MUTATING = {'POST', 'PUT', 'DELETE', 'PATCH'}

#: The one CSRF exemption: the MCP route's only credential is a bearer key in a header and it
#: never reads the session cookie (app/routes/ai_mcp.py, dev/changelog/1811). Its own refusals
#: without that key are tests/test_mcp_server.py's.
_CSRF_EXEMPT_ENDPOINTS = {'mcp.endpoint'}
#: And every route of the player API, whose only credential is a paired TV's device token in a
#: header (app/routes/player_api.py, dev/changelog/2292). Its refusals without one are
#: tests/test_player_api.py's.
_CSRF_EXEMPT_BLUEPRINTS = {'player_api'}


class CsrfSweepTests(unittest.TestCase):
    """CSRF is active (make_test_app does NOT disable it). Fire every mutating rule with
    no token and a dummy id; the pre-request CSRF check must reject before routing to the
    view, so the id never matters."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def _concrete_path(self, rule):
        # Substitute a harmless value for each converter arg.
        path = rule.rule
        for arg in rule.arguments:
            conv = rule._converters.get(arg)
            val = '1' if conv is not None and conv.__class__.__name__.startswith(('Integer', 'Float')) else 'x'
            path = path.replace(f'<{arg}>', val).replace(f'<int:{arg}>', val)\
                       .replace(f'<float:{arg}>', val).replace(f'<path:{arg}>', val)\
                       .replace(f'<string:{arg}>', val)
        return path

    def test_the_sweep_fills_in_every_placeholder(self):
        """dev/docs/BUGS.md 2026-11-10: a path still holding `<int:channel_id>` matches no
        route, so the request 404s before the CSRF check and proves nothing about it."""
        rules = [rule for rule in self.t.app.url_map.iter_rules()
                 if (rule.methods or set()) & _MUTATING]
        with_values = [rule for rule in rules if '<' in rule.rule]
        self.assertTrue(with_values, 'no mutating route takes a value - the check would be vacuous')
        self.assertEqual([self._concrete_path(rule) for rule in rules
                          if '<' in self._concrete_path(rule)], [])

    def test_every_mutating_route_rejects_missing_token(self):
        offenders = []
        for rule in self.t.app.url_map.iter_rules():
            methods = (rule.methods or set()) & _MUTATING
            if (not methods or rule.endpoint in _CSRF_EXEMPT_ENDPOINTS
                    or rule.endpoint.split('.')[0] in _CSRF_EXEMPT_BLUEPRINTS):
                continue
            path = self._concrete_path(rule)
            method = 'POST' if 'POST' in methods else sorted(methods)[0]
            resp = self.t.client.open(path, method=method)
            # Rejected without executing: CSRF returns 400 (api/json) or 302 (html
            # redirect). It must never 200 (executed) or 500 (crashed), and a 404 means
            # the request never reached a route to be rejected from.
            if resp.status_code in (200, 404, 500):
                offenders.append(f'{method} {path} -> {resp.status_code}')
        self.assertEqual(offenders, [], f'mutating routes not rejected without CSRF: {offenders}')

    def test_every_exempt_endpoint_exists(self):
        endpoints = {rule.endpoint for rule in self.t.app.url_map.iter_rules()}
        self.assertEqual(_CSRF_EXEMPT_ENDPOINTS - endpoints, set())
        self.assertEqual(_CSRF_EXEMPT_BLUEPRINTS - {e.split('.')[0] for e in endpoints}, set())


class CsrfEnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_api_route_returns_error_envelope(self):
        resp = self.t.client.post('/api/guide/channels/1/add')
        self.assertEqual(resp.status_code, 400)
        body = resp.get_json()
        self.assertIsNotNone(body, 'API CSRF failure must return JSON, not an HTML page')
        self.assertIn('error', body)
        self.assertNotIn('success', body)

    def test_json_accept_header_returns_error_envelope(self):
        # A non-/api/ route asked for JSON via Accept still gets the envelope.
        resp = self.t.client.post('/recordings/1/delete-json',
                                  headers={'Accept': 'application/json'})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('error', resp.get_json())


if __name__ == '__main__':
    unittest.main(verbosity=2)
