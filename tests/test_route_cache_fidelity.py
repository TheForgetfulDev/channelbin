"""tests/support/routecache.py must be invisible to everything except the clock.

routecache memoizes werkzeug's per-Rule compile() across the throwaway apps the suite
builds, replaying five underscore-prefixed attributes onto each new Rule instead of
recompiling. That is a monkeypatch of third-party internals, and werkzeug is unpinned
(requirements.txt says Flask>=3.0), so the assumptions it rests on are asserted here
rather than trusted: a memoized app must route and build URLs exactly like one built with
werkzeug's real compile().

If this file goes red after a dependency bump, the fix is to update (or delete)
tests/support/routecache.py for the new werkzeug - never to relax these assertions. The
suite is correct without the optimization, just ~60s slower.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import routecache  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402


def _sample_args(rule):
    """Concrete values for a rule's placeholders, typed to match its converters."""
    args = {}
    for name, converter in rule._converters.items():
        kind = type(converter).__name__
        if 'Number' in kind or 'Integer' in kind or 'Float' in kind:
            args[name] = 1
        elif 'Path' in kind:
            args[name] = 'a/b'
        else:
            args[name] = 'x'
    return args


def _fingerprint(app):
    """Everything observable about the app's routing table, as comparable data."""
    adapter = app.url_map.bind('localhost')
    rows = []
    for rule in app.url_map.iter_rules():
        entry = {
            'rule': rule.rule,
            'endpoint': rule.endpoint,
            'methods': sorted(rule.methods or ()),
            'defaults': repr(rule.defaults),
            'converters': sorted((k, type(v).__name__) for k, v in rule._converters.items()),
            'arguments': sorted(rule.arguments),
            'trace': list(rule._trace),
        }
        try:
            entry['built'] = adapter.build(rule.endpoint, _sample_args(rule),
                                           method=next(iter(sorted(rule.methods or ['GET']))))
        except Exception as exc:  # noqa: BLE001 - the failure itself is the comparable value
            entry['built'] = f'<{type(exc).__name__}: {exc}>'
        rows.append(entry)
    return sorted(rows, key=lambda r: (r['rule'], r['endpoint']))


class RouteCacheFidelityTests(unittest.TestCase):
    """A memoized app and a real-compile app must be indistinguishable."""

    def setUp(self):
        self.was_installed = routecache.is_installed()

    def tearDown(self):
        if self.was_installed and not routecache.is_installed():
            routecache.install()

    def _build_fingerprint(self, memoized):
        if memoized:
            routecache.install()
        else:
            routecache.uninstall()
        t = make_test_app()
        try:
            return _fingerprint(t.app)
        finally:
            t.cleanup()

    def test_memoized_routing_table_matches_real_compile(self):
        memo = self._build_fingerprint(memoized=True)
        real = self._build_fingerprint(memoized=False)
        self.assertEqual(len(memo), len(real),
                         f'route count differs: {len(memo)} memoized vs {len(real)} real')
        for m, r in zip(memo, real):
            self.assertEqual(m, r, f'memoized rule differs from a real-compiled one:\n'
                                   f'  memoized: {m}\n  real:     {r}')

    def test_memoized_matching_resolves_the_same_endpoints(self):
        """Building is one direction; matching is the other, and it reads _parts."""
        routecache.uninstall()
        t_real = make_test_app()
        try:
            paths = []
            adapter = t_real.app.url_map.bind('localhost')
            for rule in t_real.app.url_map.iter_rules():
                if 'GET' not in (rule.methods or ()):
                    continue
                try:
                    paths.append(adapter.build(rule.endpoint, _sample_args(rule), method='GET'))
                except Exception:  # noqa: BLE001 - unbuildable rules are not part of this check
                    continue
            expected = [self._match(t_real.app, p) for p in paths]
        finally:
            t_real.cleanup()

        routecache.install()
        t_memo = make_test_app()
        try:
            got = [self._match(t_memo.app, p) for p in paths]
        finally:
            t_memo.cleanup()

        self.assertTrue(paths, 'no buildable GET routes found - the check would be vacuous')
        for path, e, g in zip(paths, expected, got):
            self.assertEqual(e, g, f'{path} matched {g} under the route cache but {e} '
                                   f'under werkzeug\'s real compile()')

    @staticmethod
    def _match(app, path):
        adapter = app.url_map.bind('localhost')
        try:
            return adapter.match(path, method='GET')
        except Exception as exc:  # noqa: BLE001 - the failure is the comparable value
            return f'<{type(exc).__name__}>'

    def test_an_app_keeps_its_own_converters(self):
        """dev/docs/BUGS.md 2026-12-26 05:37: a bare Flask() that registered the player API's blueprint first
        left its unbounded `int` in the real app's rules for the rest of the process."""
        from werkzeug.routing import IntegerConverter, Map, Rule

        class Bounded(IntegerConverter):
            pass

        routecache.install()
        rule = '/an-app-keeps-its-own-converters/<int:n>'
        kinds = []
        for converters in (None, {'int': Bounded}, None):
            table = Map([Rule(rule, endpoint='x')], converters=converters)
            kinds.append(type(next(table.iter_rules())._converters['n']))
        self.assertEqual(kinds, [IntegerConverter, Bounded, IntegerConverter])

    def test_a_missing_value_is_a_build_error_on_a_memoized_app(self):
        """dev/docs/BUGS.md 2026-11-10: a replayed rule had no `arguments`.

        werkzeug decides whether a rule can build a URL from the values it was given by
        reading the rule's `arguments`. With that set empty every rule looked buildable
        from nothing, so url_for() with a value missing raised the builder's TypeError in
        every test app after the first, where production raises BuildError.
        """
        from werkzeug.routing import BuildError

        routecache.install()
        for _ in range(2):
            t = make_test_app()
            try:
                adapter = t.app.url_map.bind('localhost')
                with_values = [rule for rule in t.app.url_map.iter_rules()
                               if rule._converters and not rule.defaults]
                self.assertTrue(with_values, 'no rule takes a value - the check would be vacuous')
                for rule in with_values:
                    self.assertEqual(rule.arguments, set(rule._converters), rule.rule)
                    with self.assertRaises(BuildError, msg=rule.rule):
                        adapter.build(rule.endpoint, {}, method=sorted(rule.methods)[0])
            finally:
                t.cleanup()

    def test_a_replayed_rule_owns_its_arguments(self):
        """The names are copied onto each rule, so one app adding to its set (werkzeug
        never does, a test might) cannot reach the next app's rules."""
        routecache.install()
        first = make_test_app()
        try:
            for rule in first.app.url_map.iter_rules():
                rule.arguments.add('added_by_the_first_app')
        finally:
            first.cleanup()
        second = make_test_app()
        try:
            for rule in second.app.url_map.iter_rules():
                self.assertNotIn('added_by_the_first_app', rule.arguments, rule.rule)
        finally:
            second.cleanup()

    def test_cached_builders_are_rebound_per_rule(self):
        """A replayed _build must belong to the rule it was replayed onto.

        This is the aliasing bug the memoization could plausibly introduce: leaving the
        cached bound method attached to whichever rule compiled first would silently build
        URLs against a torn-down app's Map.
        """
        routecache.install()
        t = make_test_app()
        try:
            for rule in t.app.url_map.iter_rules():
                self.assertIs(rule._build.__self__, rule,
                              f'{rule.rule}: _build is bound to another Rule instance')
                self.assertIs(rule._build_unknown.__self__, rule,
                              f'{rule.rule}: _build_unknown is bound to another Rule instance')
                self.assertIs(rule.map, t.app.url_map,
                              f'{rule.rule}: rule escaped its own Map')
        finally:
            t.cleanup()


if __name__ == '__main__':
    unittest.main(verbosity=2)
