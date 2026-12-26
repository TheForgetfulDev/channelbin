"""An icon of app/icons.py drawn with Pillow, for a picture ChannelBin draws itself (an Up next
page, app/sports_screen_draw.py). The shape is read from the same generated sprite the web pages use
(static/icons/mdi-sprite.svg), so a meaning has one picture everywhere and no icon is stored twice.

It reads the path commands the sprite's sport icons are made of: M, L, H, V, C, S and Z. An icon
using another raises, and tests/test_sports_up_next.py draws every sport's icon.
"""
import os
import re
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw

SPRITE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'icons', 'mdi-sprite.svg')
#: Every icon's own square.
VIEW = 24
_TOKEN = re.compile(r'[A-Za-z]|-?(?:\d+\.\d*|\.\d+|\d+)')
_ARGS = {'M': 2, 'L': 2, 'H': 1, 'V': 1, 'C': 6, 'S': 4, 'Z': 0}
_CURVE_STEPS = 12
_SCALE = 4


@lru_cache(maxsize=1)
def _sprite() -> str:
    with open(SPRITE, encoding='utf-8') as fh:
        return fh.read()


def _path(name: str) -> str:
    found = re.search(rf'<symbol id="i-{re.escape(name)}"[^>]*><path d="([^"]+)"', _sprite())
    if found is None:
        raise ValueError(f'The icon sprite has no "{name}"')
    return found.group(1)


def outlines(d: str) -> list:
    """The closed shapes of an SVG path, each a list of (x, y), its curves as short lines."""
    tokens = _TOKEN.findall(d)
    shapes, points = [], []
    x = y = 0.0
    bend = None     # the last curve's second handle, which S mirrors
    i, command = 0, ''
    while i < len(tokens):
        if tokens[i].isalpha():
            command = tokens[i]
            i += 1
        kind = command.upper()
        if kind not in _ARGS:
            raise ValueError(f'An icon path uses "{command}", which this does not draw')
        n = _ARGS[kind]
        v = [float(t) for t in tokens[i:i + n]]
        i += n
        dx, dy = (x, y) if command.islower() else (0.0, 0.0)
        if kind == 'Z':
            if points:
                x, y = points[0]
                shapes.append(points)
            points, bend = [], None
            continue
        if kind == 'M':
            if points:
                shapes.append(points)
            x, y = v[0] + dx, v[1] + dy
            points = [(x, y)]
            command = 'l' if command == 'm' else 'L'    # more pairs after a move are lines
            bend = None
            continue
        if not points:
            points = [(x, y)]   # a shape begun right after a Z starts where that one did
        if kind in ('C', 'S'):
            if kind == 'S':
                v = [2 * x - bend[0] - dx, 2 * y - bend[1] - dy] + v if bend else [x - dx, y - dy] + v
            ax, ay, bx, by, ex, ey = (a + (dy if k % 2 else dx) for k, a in enumerate(v))
            for step in range(1, _CURVE_STEPS + 1):
                t = step / _CURVE_STEPS
                u = 1 - t
                points.append((u ** 3 * x + 3 * u * u * t * ax + 3 * u * t * t * bx + t ** 3 * ex,
                               u ** 3 * y + 3 * u * u * t * ay + 3 * u * t * t * by + t ** 3 * ey))
            x, y, bend = ex, ey, (bx, by)
            continue
        if kind == 'H':
            x = v[0] + dx
        elif kind == 'V':
            y = v[0] + dy
        else:
            x, y = v[0] + dx, v[1] + dy
        points.append((x, y))
        bend = None
    if points:
        shapes.append(points)
    return shapes


@lru_cache(maxsize=32)
def icon_mask(name: str, size: int) -> Image.Image:
    """The icon `name` (a meaning in app/icons.py) as a `size` square mask. A shape inside another is
    a hole in it."""
    big = size * _SCALE
    k = big / VIEW
    mask = Image.new('L', (big, big), 0)
    for shape in outlines(_path(name)):
        if len(shape) < 3:
            continue
        one = Image.new('L', (big, big), 0)
        ImageDraw.Draw(one).polygon([(px * k, py * k) for px, py in shape], fill=255)
        mask = ImageChops.difference(mask, one)
    return mask.resize((size, size), Image.LANCZOS)
