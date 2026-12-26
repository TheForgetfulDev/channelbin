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

#: A string with half of a surrogate pair in it (`"\\ud800"`), which `json.loads` reads and
#: nothing can encode: hashing it or binding it into SQLite raises `UnicodeEncodeError`, a 500
#: that an open route of the player API handed to anyone who could reach it.
TEXT_PROBLEM = 'Some text in the request is not valid Unicode (half of a surrogate pair).'

NUMBER_PROBLEM = ('A number in the request is too large to use, or is not a real number '
                  '(Infinity or NaN). Numbers go up to 9223372036854775807.')


def is_whole(value) -> bool:
    """Whether a value read from JSON (a request body, a stored answer) is a whole number.
    `true` and `false` are ints to Python and never count: an id of `true` is not row 1."""
    return isinstance(value, int) and not isinstance(value, bool)


def whole_number(text) -> int:
    """A whole number read from text (a query-string value, digits sent as a JSON string), or
    ValueError when it is not one or is past what SQLite stores. `request.args.get(name,
    type=whole_number)` reads a too-long number as absent, like any other value that is not a
    number; a bare `type=int` would bind it and answer 500 (dev/changelog/2346)."""
    if isinstance(text, bool):
        raise ValueError('not a whole number')
    number = int(text)
    if abs(number) > MAX_MAGNITUDE:
        raise ValueError('past what SQLite stores')
    return number


def whole_number_or_none(text):
    """whole_number(), with None where it would raise."""
    try:
        return whole_number(text)
    except (TypeError, ValueError):
        return None


def number_problem(body):
    """NUMBER_PROBLEM when any number anywhere in a parsed JSON body is non-finite or larger
    than MAX_MAGNITUDE, TEXT_PROBLEM when any string or key in it cannot be encoded, else
    None."""
    pending = [body]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, str):
            try:
                value.encode('utf-8')
            except UnicodeEncodeError:
                return TEXT_PROBLEM
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, float):
            if not math.isfinite(value) or abs(value) > MAX_MAGNITUDE:
                return NUMBER_PROBLEM
        elif is_whole(value):
            if abs(value) > MAX_MAGNITUDE:
                return NUMBER_PROBLEM
    return None
