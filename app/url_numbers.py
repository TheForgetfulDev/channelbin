"""Which numbers a web address may carry.

Werkzeug's `<int:...>` accepts digits of any length, and an id past 64 bits bound into SQLite
raises `OverflowError`, so `/recordings/99999999999999999999` answered 500
(dev/changelog/2270). `app/__init__.py` registers the converter below as the app's `int`, so
such an address matches no route and answers 404 like any other id that names nothing.
`app/json_numbers.py` is the same bound for a number in a request body.
"""
from werkzeug.routing import IntegerConverter as _WerkzeugIntegerConverter

from .json_numbers import MAX_MAGNITUDE


class IntegerConverter(_WerkzeugIntegerConverter):
    """The app's `int` address converter: Werkzeug's, with `max` never above what SQLite
    stores in an INTEGER, and `min` never below it for a signed number.

    It keeps Werkzeug's class name on purpose. The route sweeps
    (tests/test_csrf_envelope.py, tests/test_malformed_input_routes.py,
    tests/test_route_cache_fidelity.py) pick a placeholder value by a converter's class name,
    and a renamed class would hand every `<int:...>` rule the string 'x'.

    `any_length=True` is Werkzeug's behavior, for a route that answers a too-long number in
    its own words: the IPTV output's stream and logo addresses check the login first and
    answer in JSON (app/routes/output_feed.py)."""

    def __init__(self, map, *args, any_length=False, **kwargs):
        super().__init__(map, *args, **kwargs)
        if any_length:
            return
        if self.max is None or self.max > MAX_MAGNITUDE:
            self.max = MAX_MAGNITUDE
        # A signed number is bounded below too; an unsigned one cannot go under zero.
        if self.signed and (self.min is None or self.min < -MAX_MAGNITUDE):
            self.min = -MAX_MAGNITUDE
