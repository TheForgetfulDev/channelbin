"""Which numbers a JSON request body may carry.

`json.loads` reads `1e999`, `Infinity` and `NaN` as non-finite floats and a literal of any
length as an int. A view that calls `int()` on a non-finite float raises `OverflowError` (or
`ValueError` for NaN), and one that binds an int past 64 bits into SQLite raises
`OverflowError`, so each answered 500 at the routes that read a number (dev/changelog/2178). The request hook in `app/__init__.py` refuses
such a body once, for every route, beside the check that the body is an object.
"""
import math

# What SQLite can store as an INTEGER; no id, count or amount this app reads is larger.
# duplicated from app/pip_channels.py REF_MAX, which names the bound for its own ids and
# imports nothing from the request layer. The address converter (app/url_numbers.py) and the
# IPTV output's routes read this one.
MAX_MAGNITUDE = 2 ** 63 - 1

NUMBER_PROBLEM = ('A number in the request is too large to use, or is not a real number '
                  '(Infinity or NaN). Numbers go up to 9223372036854775807.')


def number_problem(body):
    """NUMBER_PROBLEM when any number anywhere in a parsed JSON body is non-finite or larger
    than MAX_MAGNITUDE, else None."""
    pending = [body]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, float):
            if not math.isfinite(value) or abs(value) > MAX_MAGNITUDE:
                return NUMBER_PROBLEM
        elif isinstance(value, int) and not isinstance(value, bool):
            if abs(value) > MAX_MAGNITUDE:
                return NUMBER_PROBLEM
    return None
