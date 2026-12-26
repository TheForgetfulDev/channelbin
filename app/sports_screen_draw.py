"""The waiting screen's still layers, drawn with Pillow, and the motion ffmpeg adds over them.

Geometry is dev/mockups/55's look 7 (`55-page.css`, the `.d7-*`, `.badge-disc`, `.sweep` and
`.tk*` rules) in the pixels of the 1920x1080 picture. app/sports_screen.py decides what is drawn
(a Screen); this module only draws it.

Nothing moves the picture itself: a slow drift of a few pixels was there against burn-in and read
as a shaky camera, so the light band that crosses the screen is the only burn-in protection
(dev/changelog/2342).
"""
import logging
import math
import os
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .ui_constants import hex_rgb

log = logging.getLogger(__name__)

W, H = 1920, 1080
FPS = 30

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONT_DIR = os.path.join(_ROOT, 'static', 'fonts')
LOGO = os.path.join(_ROOT, 'static', 'img', 'logo', 'channelbin-logo.png')
#: Inter 4.1's static faces. TTF, not the web pages' .woff2: those are a Latin subset with no 800,
#: and a font a renderer cannot read falls back to another with no error (dev/changelog/1528).
_FONT_FILES = {400: 'Inter-Regular.ttf', 600: 'Inter-SemiBold.ttf', 700: 'Inter-Bold.ttf',
               800: 'Inter-ExtraBold.ttf'}

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
LIVE = (0xff, 0x8a, 0x80)
SOFT = (0xd7, 0xda, 0xe0)
LATER = (0xae, 0xb4, 0xbe)
EMPTY = (0xc3, 0xc7, 0xcf)
BAND_MID = (0x16, 0x18, 0x1c)
TICKER_BG = (0x13, 0x14, 0x17)
AMBER = (0xd9, 0xa6, 0x2e)

#: Redirect mode's crawl, in pixels a frame: 240 px/s at 30 fps, whole pixels so every frame of
#: the text is sharp.
CRAWL_PX = 8
#: The shimmer crosses every 10 s, scaled to a whole number of cycles inside the loop.
SHIMMER_FRAMES = 10 * FPS
#: Every loop is a whole number of these frames: 16 frames at 30 fps are exactly 25 AAC frames of
#: 1024 samples at 48 kHz, so the clip's audio ends where its video does and a loop's seam leaves
#: no gap in either but the encoder's own priming (dev/changelog/1533).
LOOP_UNIT = 16
#: The loop with no ticker: about 30 s, a whole number of LOOP_UNITs.
PLAIN_LOOP_FRAMES = 57 * LOOP_UNIT
#: An Up next page is up this long, a whole number of LOOP_UNITs: 10.13 s (dev/changelog/1614).
PAGE_FRAMES = 19 * LOOP_UNIT
#: The checkered flag of a field event moves 60 px/s; one tile is 60 px.
FLAG_TILE = 60
FLAG_PX = 2

TICKER_TOP = 944
TICKER_H = 100
TICKER_BORDER = 4
CRAWL_SIZE = 42
LABEL_SIZE = 38


@lru_cache(maxsize=64)
def font(weight: int, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(os.path.join(FONT_DIR, _FONT_FILES[weight]), size)


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def _length(text: str, f, spacing: float = 0) -> float:
    return f.getlength(text) + spacing * len(text)


def _baseline(top: float, f, line_height: float = None) -> float:
    """The baseline of a line whose box starts at `top`, as CSS places it: the font's ascent and
    descent centered in the line box ("normal" is the two together)."""
    asc, desc = f.getmetrics()
    box = line_height if line_height is not None else asc + desc
    return top + (box - (asc + desc)) / 2 + asc


def _wrap(text: str, f, max_w: float) -> list:
    """Greedy word wrap; a word wider than the line is left on a line of its own."""
    lines, line = [], ''
    for word in text.split():
        trial = f'{line} {word}' if line else word
        if line and f.getlength(trial) > max_w:
            lines.append(line)
            line = word
        else:
            line = trial
    if line:
        lines.append(line)
    return lines


def ellipsize(text: str, f, max_w: float, spacing: float = 0) -> str:
    if _length(text, f, spacing) <= max_w:
        return text
    while text and _length(text + '...', f, spacing) > max_w:
        text = text[:-1]
    return text.rstrip() + '...'


def fit_lines(text: str, weight: int, size: int, max_w: float, max_lines: int, min_size: int) -> tuple:
    """(font, lines) for `text` in at most `max_lines` lines of `max_w`: wrapped at `size` first,
    then smaller a step at a time down to `min_size`, then ellipsized on the last line."""
    for s in range(size, min_size - 1, -2):
        f = font(weight, s)
        lines = _wrap(text, f, max_w)
        if len(lines) <= max_lines and all(f.getlength(x) <= max_w for x in lines):
            return f, lines
    f = font(weight, min_size)
    lines = _wrap(text, f, max_w)
    kept = lines[:max_lines]
    rest = ' '.join(lines[max_lines - 1:])
    kept[-1] = ellipsize(rest + ('' if len(lines) <= max_lines else ' '), f, max_w)
    return f, [x if f.getlength(x) <= max_w else ellipsize(x, f, max_w) for x in kept]


def fit_line(text: str, weight: int, size: int, max_w: float, min_size: int, spacing_em: float = 0) -> tuple:
    """(font, text) on one line: smaller a step at a time down to `min_size`, then ellipsized."""
    for s in range(size, min_size - 1, -2):
        f = font(weight, s)
        if _length(text, f, spacing_em * s) <= max_w:
            return f, text
    f = font(weight, min_size)
    return f, ellipsize(text, f, max_w, spacing_em * min_size)


class _Canvas:
    """One 1920x1080 picture being drawn, with the shadowed text gathered on a mask so one blur
    serves every shadow."""

    def __init__(self):
        self.img = Image.new('RGB', (W, H), BLACK)
        self.draw = ImageDraw.Draw(self.img, 'RGBA')
        self._shadowed = []

    def text(self, xy, text, f, fill, *, anchor='ls', spacing=0.0, shadow=False, alpha=255):
        """Draw a line of text; with `shadow` it waits for shadow_pass(), which lays the shadow
        first and the text over it."""
        if shadow:
            self._shadowed.append((xy, text, f, anchor, spacing, fill, alpha))
            return
        color = fill + (alpha,)
        if not spacing:
            self.draw.text(xy, text, font=f, fill=color, anchor=anchor)
            return
        # Letter-spaced text (CSS letter-spacing): one glyph at a time from the left edge.
        x, y = xy
        width = _length(text, f, spacing)
        if anchor[0] == 'm':
            x -= width / 2
        elif anchor[0] == 'r':
            x -= width
        for ch in text:
            self.draw.text((x, y), ch, font=f, fill=color, anchor='l' + anchor[1])
            x += f.getlength(ch) + spacing

    def shadow_pass(self):
        """Draw the waiting shadowed text: its shadow (0 4px 18px rgba(0,0,0,.6)) over what is
        drawn so far, then the text."""
        if not self._shadowed:
            return
        mask = Image.new('L', (W, H), 0)
        d = ImageDraw.Draw(mask)
        for (x, y), text, f, anchor, spacing, _fill, _alpha in self._shadowed:
            if spacing:
                width = _length(text, f, spacing)
                x0 = x - width / 2 if anchor[0] == 'm' else x - width if anchor[0] == 'r' else x
                for ch in text:
                    d.text((x0, y + 4), ch, font=f, fill=255, anchor='l' + anchor[1])
                    x0 += f.getlength(ch) + spacing
            else:
                d.text((x, y + 4), text, font=f, fill=255, anchor=anchor)
        mask = mask.filter(ImageFilter.GaussianBlur(9)).point(lambda v: v * 6 // 10)
        self.img.paste(BLACK, (0, 0), mask)
        waiting, self._shadowed = self._shadowed, []
        for xy, text, f, anchor, spacing, fill, alpha in waiting:
            self.text(xy, text, f, fill, anchor=anchor, spacing=spacing, alpha=alpha)


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------

def _color_at(stops, t: float) -> tuple:
    if t <= stops[0][0]:
        return stops[0][1]
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        if t <= p1:
            f = 0 if p1 == p0 else (t - p0) / (p1 - p0)
            return tuple(round(a + (b - a) * f) for a, b in zip(c0, c1))
    return stops[-1][1]


def gradient(size, angle: float, stops, mode: str = 'RGB') -> Image.Image:
    """A CSS linear-gradient(<angle>deg, ...) filling `size`. `stops` are [(position, color)], a
    position a fraction of the gradient line (1.3 is 130%), a color a tuple in `mode`."""
    w, h = size
    a = math.radians(angle)
    dx, dy = math.sin(a), -math.cos(a)
    length = abs(w * dx) + abs(h * dy)
    k = 2048
    strip = Image.new(mode, (k, 3))
    if mode == 'L':
        stops = [(p, (v,)) for p, v in stops]
    row = [_color_at(stops, i / (k - 1)) for i in range(k)]
    if mode == 'L':
        row = [v[0] for v in row]
    strip.putdata(row * 3)
    s = (k - 1) / length
    c = (-(w / 2) * dx - (h / 2) * dy) * s + (k - 1) / 2
    return strip.transform(size, Image.AFFINE, (dx * s, dy * s, c, 0, 0, 1.5), resample=Image.BILINEAR)


def _aa_mask(size, paint, scale: int = 4) -> Image.Image:
    """An anti-aliased mask: `paint(draw, scale)` draws at `scale` times and it is shrunk."""
    big = Image.new('L', (size[0] * scale, size[1] * scale), 0)
    paint(ImageDraw.Draw(big), scale)
    return big.resize(size, Image.LANCZOS)


def _polygon_mask(size, points) -> Image.Image:
    return _aa_mask(size, lambda d, s: d.polygon([(x * s, y * s) for x, y in points], fill=255))


def _disc_mask(d: int) -> Image.Image:
    return _aa_mask((d, d), lambda dr, s: dr.ellipse((0, 0, d * s - 1, d * s - 1), fill=255))


@lru_cache(maxsize=8)
def _logo(size: int) -> Image.Image:
    return Image.open(LOGO).convert('RGBA').resize((size, size), Image.LANCZOS)


#: The largest badge that is decoded. The download is checked by its header and its bytes only
#: (app/sports_images.py), and a PNG of a few hundred KB can declare a picture that decodes to
#: hundreds of MB; TheSportsDB's badges are 512 px square.
BADGE_MAX_PIXELS = 4096 * 4096


@lru_cache(maxsize=32)
def _badge_image(path: str, box: int, _stamp) -> Image.Image:
    """A downloaded badge fitted into a `box` square. `_stamp` (size, mtime) keys the cache to the
    file as it is now."""
    with Image.open(path) as im:
        if im.width * im.height > BADGE_MAX_PIXELS:
            raise ValueError(f'it is {im.width} x {im.height}, larger than a badge is ever drawn from')
        im = im.convert('RGBA')
        im.thumbnail((box, box), Image.LANCZOS)
        return im.copy()


def _badge_for(path):
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return path, (st.st_size, int(st.st_mtime))


#: What decoding a downloaded badge can raise: a file that is not a picture, a truncated one, one
#: past BADGE_MAX_PIXELS or past Pillow's own limit.
_BAD_BADGE = (OSError, ValueError, SyntaxError, Image.DecompressionBombError)


def badge_problem(path) -> str:
    """Why the badge file at `path` is drawn as the team's code, or '' when it decodes or there is
    none: the same decode badge_disc() makes, asked without drawing so a play can say it
    (output_feed, dev/changelog/1587). Logs nothing; the draw's own WARNING is the log's record."""
    badge = _badge_for(path)
    if badge is None:
        return ''
    try:
        _badge_image(badge[0], 64, badge[1])
    except _BAD_BADGE as exc:
        return str(exc) or type(exc).__name__
    return ''


def _decoded_badge(badge, box: int, instead: str = "team's code"):
    """The badge fitted into `box`, or None when there is none or its file cannot be decoded: the
    disc then shows the team's code, as it does with no badge. A badge is a download, and one bad
    file must not cost a channel its whole waiting screen (dev/docs/BUGS.md 2026-11-15 01:36 PM)."""
    if badge is None:
        return None
    try:
        return _badge_image(badge[0], box, badge[1])
    except _BAD_BADGE as exc:
        log.warning('The badge %s cannot be read as a picture (%s), so the waiting screen draws the '
                    '%s in its place', badge[0], exc, instead)
        return None


def badge_disc(cv: _Canvas, cx: float, cy: float, side, *, inner: int, border: int, ring: int,
               code_size: int, drop: bool):
    """`.badge-disc`: the team's first color with its second as the border and a white ring, its
    short code in the middle, or its downloaded badge on white in place of the code."""
    first, second = (hex_rgb(c) for c in side.colors)
    outer = inner + 2 * border + 2 * ring
    left, top = round(cx - outer / 2), round(cy - outer / 2)
    if drop:
        # box-shadow: 0 16px 40px rgba(0,0,0,.5)
        pad = 60
        sh = Image.new('L', (outer + 2 * pad, outer + 2 * pad), 0)
        sh.paste(_disc_mask(outer - 2 * ring), (pad + ring, pad + ring))
        sh = sh.filter(ImageFilter.GaussianBlur(20)).point(lambda v: v // 2)
        cv.img.paste(BLACK, (left - pad, top - pad + 16), sh)
    cv.img.paste(WHITE, (left, top), _disc_mask(outer))
    cv.img.paste(second, (left + ring, top + ring), _disc_mask(outer - 2 * ring))
    im = _decoded_badge(_badge_for(side.badge), round(inner * 0.8))
    fill = WHITE if im is not None else first
    cv.img.paste(fill, (left + ring + border, top + ring + border), _disc_mask(inner))
    if im is not None:
        cv.img.paste(im, (round(cx - im.width / 2), round(cy - im.height / 2)), im)
        return
    f, code = fit_line(side.code, 800, code_size, inner * 0.9, max(10, code_size // 2))
    # text-shadow: 0 3px 8px rgba(0,0,0,.6), local to the disc.
    pad = 20
    tw = round(inner + 2 * pad)
    sh = Image.new('L', (tw, tw), 0)
    ImageDraw.Draw(sh).text((tw / 2, tw / 2 + 3), code, font=f, fill=255, anchor='mm')
    sh = sh.filter(ImageFilter.GaussianBlur(4)).point(lambda v: v * 6 // 10)
    cv.img.paste(BLACK, (round(cx - tw / 2), round(cy - tw / 2)), sh)
    cv.draw.text((cx, cy), code, font=f, fill=WHITE, anchor='mm')


def _checker(size, cell: int, phase: int = 0, alpha: int = 255) -> Image.Image:
    """`repeating-conic-gradient(#fff 0 25%, #000 0 50%)` on a 2*cell tile: white top right and
    bottom left. `phase` shifts it left, for the moving flag."""
    w, h = size
    tile = Image.new('RGBA', (2 * cell, 2 * cell), BLACK + (alpha,))
    d = ImageDraw.Draw(tile)
    d.rectangle((cell, 0, 2 * cell - 1, cell - 1), fill=WHITE + (alpha,))
    d.rectangle((0, cell, cell - 1, 2 * cell - 1), fill=WHITE + (alpha,))
    out = Image.new('RGBA', size)
    for y in range(0, h, 2 * cell):
        for x in range(-phase, w, 2 * cell):
            out.paste(tile, (x, y))
    return out


# ---------------------------------------------------------------------------
# Look 7
# ---------------------------------------------------------------------------

HERO_H = 620


def _hero(cv: _Canvas, screen, game):
    if game is not None and not game.field:
        away, home = (hex_rgb(game.away.colors[0]), hex_rgb(game.home.colors[0]))
        a = gradient((W, HERO_H), 160, [(0, away), (1.3, BLACK)])
        h = gradient((W, HERO_H), 200, [(0, home), (1.3, BLACK)])
        mask = _polygon_mask((W, HERO_H), [(0, 0), (W * .56, 0), (W * .44, HERO_H), (0, HERO_H)])
        h.paste(a, (0, 0), mask)
        cv.img.paste(h, (0, 0))
    else:
        cv.img.paste(gradient((W, HERO_H), 160, [(0, hex_rgb(screen.color)), (1.2, BLACK)]), (0, 0))
    # .d7-hero::after: the last 160 px fade to black.
    fade = gradient((W, 160), 180, [(0, 0), (1, 255)], mode='L')
    cv.img.paste(BLACK, (0, HERO_H - 160), fade)


def _bug(cv: _Canvas, channel: str):
    """`.d7-bug`: the logo and the channel's name, on their own line at the top right."""
    f, name = fit_line(channel, 700, 30, 1100, 22)
    right = W - 110
    width = f.getlength(name)
    logo = _logo(70)
    x = right - width - 14 - 70
    alpha = Image.new('L', logo.size, 0)
    alpha.paste(logo.getchannel('A').point(lambda v: v * 9 // 10))
    cv.img.paste(logo.convert('RGB'), (round(x), 46), alpha)
    cv.text((right, _baseline(46 + (70 - sum(f.getmetrics())) / 2, f)), name, f, WHITE, anchor='rs', alpha=230)


def _kicker(cv: _Canvas, text: str, top: int = 136) -> int:
    """`.d2-kicker` in look 7: an uppercase pill. Returns the bottom of the pill."""
    text = text.upper()
    f, text = fit_line(text, 700, 38, 1400, 24, spacing_em=.08)
    spacing = .08 * f.size
    width = _length(text, f, spacing) + 68
    height = sum(f.getmetrics()) + 24
    left = (W - width) / 2
    pill = _aa_mask((round(width), round(height)),
                    lambda d, s: d.rounded_rectangle((0, 0, width * s, height * s), radius=height * s / 2, fill=255))
    cv.img.paste(BLACK, (round(left), top), pill.point(lambda v: v * 55 // 100))
    cv.text((left + 34, _baseline(top + 12, f)), text, f, WHITE, spacing=spacing)
    return top + round(height)


def _team_lines(name: str):
    return fit_lines(name, 800, 54, 562, 2, 34)


def _matchup(cv: _Canvas, game, row_top: int) -> int:
    """`.d7-row`: away's name and badge, "at", home's badge and name. Returns the row's bottom."""
    at = font(700, 46)
    at_w = at.getlength('at')
    total = 760 * 2 + 40 * 2 + at_w
    x0 = (W - total) / 2
    disc = 150 + 2 * 9
    row_h = disc
    cy = row_top + row_h / 2
    away_right = x0 + 760
    home_left = away_right + 40 + at_w + 40
    for side, disc_cx, text_x, anchor in (
            (game.away, away_right - disc / 2, away_right - disc - 30, 'rs'),
            (game.home, home_left + disc / 2, home_left + disc + 30, 'ls')):
        badge_disc(cv, disc_cx, cy, side, inner=150, border=9, ring=6, code_size=50, drop=True)
        f, lines = _team_lines(side.name)
        lh = 1.08 * f.size
        top = cy - lh * len(lines) / 2
        for i, line in enumerate(lines):
            cv.text((text_x, _baseline(top + i * lh, f, lh)), line, f, WHITE, anchor=anchor, shadow=True)
    cv.text((away_right + 40, _baseline(cy - sum(at.getmetrics()) / 2, at)), 'at', at, WHITE, alpha=217)
    return row_top + row_h


def _solo_title(cv: _Canvas, text: str, top: int) -> int:
    f, lines = fit_lines(text, 800, 84, W - 320, 2, 52)
    lh = 1.05 * f.size
    for i, line in enumerate(lines):
        cv.text((W / 2, _baseline(top + i * lh, f, lh)), line, f, WHITE, anchor='ms', shadow=True)
    return round(top + lh * len(lines))


#: Where an Up next stripe's "where" text ends: short of the right end's colored block.
BAND_WHERE_RIGHT = 1560
BAND_WHERE_W = 330


def _band(cv: _Canvas, top: int, game, ends, when: str):
    """One `.d7-band`: a later game as an edge-to-edge stripe in its two teams' colors. On an Up
    next page the name gives up its right end to where the game is on."""
    left, right = (hex_rgb(c) for c in ends)
    stops = [(0, left), (.17, left), (.1715, BAND_MID), (.8285, BAND_MID), (.83, right), (1, right)]
    cv.img.paste(gradient((W, 72), 100, stops), (0, top))
    cy = top + 36
    for side, cx in ((game.away, 165), (game.home, W - 165)):
        if side is None:
            chk = _checker((60, 60), 15).convert('RGB')
            cv.img.paste(chk, (cx - 30, round(cy - 30)))
        else:
            badge_disc(cv, cx, cy, side, inner=60, border=5, ring=3, code_size=20, drop=False)
    f, when = fit_line(when, 700, 34, 400 - 34 - 16, 26)
    cv.text((330 + 34, _baseline(cy - sum(f.getmetrics()) / 2, f)), when, f, LIVE if game.live else SOFT)
    name_w = 860 - 20
    if game.where_short:
        fw, where = fit_line(game.where_short, 600, 28, BAND_WHERE_W, 22)
        cv.text((BAND_WHERE_RIGHT, _baseline(cy - sum(fw.getmetrics()) / 2, fw)), where, fw, SOFT, anchor='rs')
        name_w = BAND_WHERE_RIGHT - fw.getlength(where) - 40 - 730
    f, name = fit_line(game.name, 600, 36, name_w, 28)
    cv.text((730, _baseline(cy - sum(f.getmetrics()) / 2, f)), name, f, WHITE)


def _note(cv: _Canvas, text: str):
    """`.d7-note`: one line at the bottom, two if it must."""
    f, lines = fit_lines(text, 400, 32, W - 220, 2, 26)
    box = sum(f.getmetrics())
    top = H - 70 - box * len(lines)
    for i, line in enumerate(lines):
        cv.text((W / 2, _baseline(top + i * box, f)), line, f, WHITE, anchor='ms', alpha=230)


def _empty(cv: _Canvas, text: str):
    """`.d7-empty`: the explanation when there is no game to show."""
    f, lines = fit_lines(text, 400, 38, W - 400, 4, 30)
    lh = 1.35 * f.size
    for i, line in enumerate(lines):
        cv.text((W / 2, _baseline(640 + i * lh, f, lh)), line, f, EMPTY, anchor='ms')


def _ticker_bar(cv: _Canvas, label: str) -> int:
    """`.tk` without its crawl: the bar and the amber label. Returns the label's right edge,
    where the crawl begins."""
    d = cv.draw
    d.rectangle((0, TICKER_TOP, W, H), fill=TICKER_BG)
    d.rectangle((0, TICKER_TOP, W, TICKER_TOP + TICKER_BORDER - 1), fill=AMBER)
    f, text = fit_line(label.upper(), 800, LABEL_SIZE, 900, 28, spacing_em=.04)
    spacing = .04 * f.size
    right = round(110 + _length(text, f, spacing) + 44)
    top = TICKER_TOP + TICKER_BORDER
    d.rectangle((0, top, right - 1, TICKER_TOP + TICKER_H - 1), fill=AMBER)
    cv.text((110, _baseline(top + (TICKER_H - TICKER_BORDER - sum(f.getmetrics())) / 2, f)),
            text, f, TICKER_BG, spacing=spacing)
    return right


# ---------------------------------------------------------------------------
# The Up next pages of rows (dev/mockups/113, dev/changelog/2368)
# ---------------------------------------------------------------------------

#: The stripes start under the page number's ring and eight fill the picture.
STRIPES_TOP, STRIPE_PITCH, STRIPE_H = 252, 100, 88
#: A league's mark on its light tile, where the stripes of a mixed list have one.
MARK_X, MARK_SIZE = 322, 76
TILE = (0xf4, 0xf5, 0xf7)
TILE_ICON = (0x2a, 0x2e, 0x36)
#: A table's last results, by letter.
FORM_FILL = {'W': (0x2e, 0x9e, 0x5b), 'D': (0x6b, 0x72, 0x80), 'L': (0xc0, 0x3a, 0x3a)}
TABLE_COLUMNS = (('Played', 960), ('Won', 1080), ('Drawn', 1200), ('Lost', 1310), ('Goals', 1440), ('Points', 1590))


def _mid(cv: _Canvas, x: float, cy: float, text: str, f, fill, anchor: str = 'l'):
    """A line of text centered on `cy`."""
    cv.text((x, _baseline(cy - sum(f.getmetrics()) / 2, f)), text, f, fill, anchor=anchor + 's')


def _league_mark(cv: _Canvas, x: int, y: int, mark):
    """A league's badge on a light tile, or its sport's icon while there is none."""
    from .icon_draw import icon_mask
    size = MARK_SIZE
    tile = _aa_mask((size, size), lambda d, s: d.rounded_rectangle((0, 0, size * s - 1, size * s - 1), radius=10 * s,
                                                                   fill=255))
    cv.img.paste(TILE, (x, y), tile)
    im = _decoded_badge(_badge_for(mark.badge), size - 12, "sport's icon")
    if im is not None:
        cv.img.paste(im, (x + (size - im.width) // 2, y + (size - im.height) // 2), im)
        return
    inner = size - 20
    cv.img.paste(TILE_ICON, (x + 10, y + 10), icon_mask(mark.icon, inner))


def _stripe(cv: _Canvas, top: int, row):
    """One event as an edge-to-edge stripe: `_band`, taller, with room for its league."""
    game = row.game
    left, end = (hex_rgb(c) for c in row.ends)
    stops = [(0, left), (.15, left), (.1515, BAND_MID), (.8485, BAND_MID), (.85, end), (1, end)]
    cv.img.paste(gradient((W, STRIPE_H), 100, stops), (0, top))
    cy = top + STRIPE_H // 2
    for side, cx in ((game.away, 150), (game.home, W - 150)):
        if side is None:
            cv.img.paste(_checker((64, 64), 16).convert('RGB'), (cx - 32, cy - 32))
        else:
            badge_disc(cv, cx, cy, side, inner=62, border=5, ring=3, code_size=22, drop=False)
    x, name_x = (424, 690) if row.mark else (330, 640)
    if row.mark:
        _league_mark(cv, MARK_X, top + (STRIPE_H - MARK_SIZE) // 2, row.mark)
    f, when = fit_line(row.when, 700, 36, name_x - x - 20, 24)
    _mid(cv, x, cy - (15 if row.league else 0), when, f, LIVE if game.live else SOFT)
    if row.league:
        fl, league = fit_line(row.league, 600, 23, name_x - x - 20, 20)
        _mid(cv, x, cy + 22, league, fl, LATER)
    # What is on the right gets the room the name can spare at its smallest: a channel's number is at
    # the end of its name, the part a cut would take.
    spare = 1600 - 36 - name_x - font(600, 26).getlength(game.name)
    fr, right = fit_line(row.right, *((800, 44, 330, 30) if row.score else (600, 28, min(420, max(280, spare)), 22)))
    _mid(cv, 1600, cy, right, fr, WHITE if row.score else SOFT, 'r')
    f, name = fit_line(game.name, 600, 38, 1600 - fr.getlength(right) - 36 - name_x, 26)
    _mid(cv, name_x, cy, name, f, WHITE)


def _stripes_page(cv: _Canvas, page):
    if page.title:
        f, title = fit_line(page.title, 700, 60, 1100, 40)
        cv.text((110, _baseline(70, f, 64)), title, f, WHITE, shadow=True)
        fs, sub = fit_line(page.sub, 600, 32, 1100, 24)
        cv.text((110, _baseline(134, fs, 40)), sub, fs, WHITE, alpha=230, shadow=True)
    else:
        _kicker(cv, page.kicker)
    cv.shadow_pass()
    for i, row in enumerate(page.stripes):
        _stripe(cv, STRIPES_TOP + i * STRIPE_PITCH, row)


def _race_page(cv: _Canvas, page):
    """The first ten of a race in two columns, or the page's note in their place."""
    y = _solo_title(cv, page.title, _kicker(cv, page.kicker) + 22)
    cv.shadow_pass()
    f, when = fit_line(page.when, 400, 32, W - 320, 26)
    cv.text((W / 2, _baseline(y + 4, f)), when, f, WHITE, anchor='ms', alpha=217)
    if not page.rows:
        _empty(cv, page.note)
        return
    top = max(420, round(y + 4 + sum(f.getmetrics()) + 20))
    for i, (place, name, team, gap) in enumerate(page.rows[:10]):
        x, y = (110 if i < 5 else 980), top + (i % 5) * 96
        cy = y + 41
        cv.draw.rectangle((x, y, x + 830, y + 82), fill=BAND_MID)
        cv.draw.rectangle((x, y, x + 90, y + 82), fill=hex_rgb(page.color))
        cv.draw.text((x + 45, cy), str(place), font=font(800, 42), fill=WHITE, anchor='mm')
        fg, gap = fit_line(gap, 600, 30, 240, 22)
        cv.draw.text((x + 806, cy), gap, font=fg, fill=SOFT, anchor='rm')
        room = 806 - 116 - fg.getlength(gap) - 24
        fn, name = fit_line(name, 700, 36, room, 26)
        cv.draw.text((x + 116, cy - (14 if team else 0)), name, font=fn, fill=WHITE, anchor='lm')
        if team:
            ft, team = fit_line(team, 400, 26, room, 20)
            cv.draw.text((x + 116, cy + 22), team, font=ft, fill=SOFT, anchor='lm')


def _table_page(cv: _Canvas, page):
    top = _kicker(cv, page.kicker) + 60
    f = font(700, 26)
    for name, x in TABLE_COLUMNS + (('Last five', 1735),):
        cv.draw.text((x, top), name, font=f, fill=SOFT, anchor='mm')
    for i, row in enumerate(page.rows):
        y = top + 34 + i * 112
        cy = y + 49
        cv.draw.rectangle((0, y, W, y + 98), fill=BAND_MID)
        cv.draw.rectangle((0, y, 96, y + 98), fill=hex_rgb(row.side.colors[0]))
        cv.draw.text((48, cy), str(row.place), font=font(800, 48), fill=WHITE, anchor='mm')
        badge_disc(cv, 170, cy, row.side, inner=60, border=5, ring=3, code_size=20, drop=False)
        fn, name = fit_line(row.side.name, 700, 40, 640, 28)
        cv.draw.text((236, cy), name, font=fn, fill=WHITE, anchor='lm')
        for (head, x), n in zip(TABLE_COLUMNS, row.numbers):
            bold = head == 'Points'
            cv.draw.text((x, cy), str(n), font=font(800, 44) if bold else font(600, 34), fill=WHITE if bold else SOFT,
                         anchor='mm')
        for k, letter in enumerate(row.form[:5]):
            cx = 1655 + k * 40
            cv.draw.ellipse((cx - 17, cy - 17, cx + 17, cy + 17), fill=FORM_FILL.get(letter, BAND_MID))
            cv.draw.text((cx, cy), letter, font=font(700, 20), fill=WHITE, anchor='mm')


_PAGES = {'stripes': _stripes_page, 'race': _race_page, 'table': _table_page}


#: The page number and its countdown: a ring at the top right, under the channel's name.
RING_X, RING_Y, RING_D, RING_W = W - 110 - 112, 128, 112, 8
#: How many of the ring's frames sit side by side in the one picture ffmpeg reads them from.
RING_COLS = 19


def _ring_mask(gone: float, alpha: int) -> Image.Image:
    """The ring with `gone` of it (0 to 1) emptied, clockwise from the top."""
    def paint(d, s):
        if gone < 1:
            inset = (RING_D / 2 - 49 - RING_W / 2) * s
            d.arc((inset, inset, RING_D * s - 1 - inset, RING_D * s - 1 - inset), -90 + 360 * gone, 270,
                  fill=alpha, width=RING_W * s)
    return _aa_mask((RING_D, RING_D), paint)


def _page_number(cv: _Canvas, number: tuple):
    """`number` is (which page, of how many): "2/4" on a dark disc with the ring's faint track. The
    ring that empties over it is the clip's (rotation_layers())."""
    at = (RING_X, RING_Y)
    cv.img.paste(BLACK, at, _disc_mask(RING_D).point(lambda v: v * 45 // 100))
    cv.img.paste(WHITE, at, _ring_mask(0, 64))
    f, text = fit_line(f'{number[0]}/{number[1]}', 700, 34, 84, 20)
    cv.draw.text((RING_X + RING_D / 2, RING_Y + RING_D / 2), text, font=f, fill=WHITE, anchor='mm')


def still(screen, number: tuple = None) -> tuple:
    """(picture, crawl_left): the 1920x1080 still of `screen`, a Screen or one of an Up next
    channel's other pages, everything that does not move, and where the ticker's crawl starts (None
    with no ticker). `number` is an Up next page's (which, of how many)."""
    cv = _Canvas()
    if screen.layout in _PAGES:
        _hero(cv, screen, None)
        _bug(cv, screen.channel)
        _PAGES[screen.layout](cv, screen)
        crawl_left = None
    else:
        crawl_left = _screen_page(cv, screen)
    if number is not None:
        _page_number(cv, number)
    return cv.img, crawl_left


def _screen_page(cv: _Canvas, screen):
    """A waiting screen's look: the next game big and the later ones under it."""
    words = screen.words
    game = screen.game
    _hero(cv, screen, game)
    _bug(cv, screen.channel)
    bottom = _kicker(cv, words.kicker)
    if game is None:
        _solo_title(cv, words.headline, bottom + 50)
        cv.shadow_pass()
        _empty(cv, words.note)
    else:
        if game.field:
            bottom = _solo_title(cv, game.name, bottom + 50)
        else:
            bottom = _matchup(cv, game, bottom + 30)
        cv.shadow_pass()
        f = font(800, 62)
        top = bottom + 22
        cv.text((W / 2, _baseline(top, f)), words.when, f, LIVE if words.live else WHITE, anchor='ms', shadow=True)
        top += sum(f.getmetrics())
        if game.venue:
            fv, venue = fit_line(game.venue, 400, 32, W - 320, 26)
            cv.text((W / 2, _baseline(top + 4, fv)), venue, fv, WHITE, anchor='ms', alpha=217)
            top += 4 + sum(fv.getmetrics())
        if game.where:
            # An Up next page's hero says where the game is on, between the venue and the stripes.
            fw, where = fit_line(game.where, 700, 34, W - 320, 26)
            cv.text((W / 2, _baseline(min(top + 16, 596 - sum(fw.getmetrics())), fw)), where, fw, SOFT,
                    anchor='ms', shadow=True)
        cv.shadow_pass()
        if screen.later:
            label = screen.later_label or f'Later on {screen.channel}'
            fl, label = fit_line(label.upper(), 700, 30, W - 220, 22, spacing_em=.1)
            cv.text((110, _baseline(636, fl)), label, fl, LATER, spacing=.1 * fl.size)
            for i, later in enumerate(screen.later[:3]):
                ends = ((later.away.colors[0], later.home.colors[0]) if not later.field
                        else (screen.color, screen.color))
                _band(cv, 688 + i * 82, later, ends, f'{later.day}  {later.clock}'.strip())
        if not words.ticker:
            _note(cv, words.note)
    crawl_left = _ticker_bar(cv, words.ticker_label) if words.ticker else None
    cv.shadow_pass()
    return crawl_left


def crawl_pass(screen) -> str:
    """One pass of the ticker's text: its sentences, each ended, with a dot between."""
    return ''.join(f'{s}.   ·   ' for s in screen.words.ticker)


# ---------------------------------------------------------------------------
# The layers ffmpeg moves, and the loop
# ---------------------------------------------------------------------------

def loop_frames(screen) -> int:
    """How many frames the clip is before it repeats: one pass of the ticker's text at CRAWL_PX
    a frame (the pass padded to a whole number of LOOP_UNITs), or PLAIN_LOOP_FRAMES with no
    ticker."""
    if not screen.words.ticker:
        return PLAIN_LOOP_FRAMES
    return _crawl_width(screen) // CRAWL_PX


def _crawl_width(screen) -> int:
    width = font(600, CRAWL_SIZE).getlength(crawl_pass(screen))
    step = CRAWL_PX * LOOP_UNIT
    return max(1, math.ceil(width / step)) * step


def _cycles(frames: int, period: int) -> float:
    """A period close to `period` that goes into `frames` a whole number of times."""
    return frames / max(1, round(frames / period))


def _field_hero(screen) -> bool:
    """The one-color hero with the checkered strip: a field event, or no game on a field league."""
    return screen.game.field if screen.game is not None else screen.field


def _motion_layers(out: dict, folder: str, flag: bool):
    """Write the pictures ffmpeg moves over a clip of out['frames'] frames into `folder`, and each
    one's numbers into `out`: the sweep, and with `flag` a field event's checkered strip."""
    frames = out['frames']
    if flag:
        # .d2-flag: the checkered strip across the top, moving, at .9 opacity.
        out['flag'] = os.path.join(folder, 'flag.png')
        _checker((W + FLAG_TILE, 60), FLAG_TILE // 2, alpha=230).save(out['flag'])
        cycles = max(1, round(frames * FLAG_PX / FLAG_TILE))
        out['flag_step'] = FLAG_TILE * cycles / frames
    # .sweep: a light band at 100deg, 40% to 60% of the way across, white at .11.
    band = gradient((W, H), 100, [(0, 0), (.4, 0), (.5, 28), (.6, 0), (1, 0)], mode='L')
    box = band.getbbox()
    band = band.crop(box)
    sweep = Image.new('RGBA', band.size, WHITE + (0,))
    sweep.putalpha(band)
    out['sweep'] = os.path.join(folder, 'sweep.png')
    sweep.save(out['sweep'])
    out['sweep_left'] = box[0]
    out['shimmer_period'] = _cycles(frames, SHIMMER_FRAMES)


def layers(screen, folder: str) -> dict:
    """Write the clip's layers into `folder` and return what the ffmpeg command needs: the paths,
    the loop length and each motion's numbers."""
    picture, crawl_left = still(screen)
    frames = loop_frames(screen)
    out = {'frames': frames, 'base': os.path.join(folder, 'base.png')}
    picture.save(out['base'])
    _motion_layers(out, folder, flag=_field_hero(screen))
    if crawl_left is not None:
        width = _crawl_width(screen)
        visible = W - crawl_left
        f = font(600, CRAWL_SIZE)
        text = crawl_pass(screen)
        strip_h = TICKER_H - TICKER_BORDER
        strip = Image.new('RGB', (width + visible, strip_h), TICKER_BG)
        d = ImageDraw.Draw(strip)
        y = _baseline((strip_h - sum(f.getmetrics())) / 2, f)
        for x in range(0, width + visible, width):
            d.text((x, y), text, font=f, fill=WHITE, anchor='ls')
        out['crawl'] = os.path.join(folder, 'crawl.png')
        strip.save(out['crawl'])
        out.update(crawl_width=width, crawl_visible=visible, crawl_x=crawl_left,
                   crawl_y=TICKER_TOP + TICKER_BORDER)
    return out


def sweep_expr(left: int, period: float) -> str:
    """The shimmer's x at frame n: held off the left edge for 60% of its period, then across the
    whole picture (`d2-sweep` keyframes: translateX(-100%) to 100%)."""
    return (f'st(0,mod(n,{period:.6f})/{period:.6f});'
            f'{left}+if(lt(ld(0),0.6),-{W},-{W}+(ld(0)-0.6)/0.4*{2 * W})')


def _still_input(index: int, fmt: str) -> str:
    """A picture read once and repeated as frame n of a 30 fps stream. An image input looped by
    the demuxer (-loop 1) is decoded again for every frame: 13 s of a 30 s clip's make, measured."""
    return f"[{index}:v]format={fmt},loop=loop=-1:size=1,settb=1/{FPS},setpts=N"


def filtergraph(spec: dict) -> str:
    """The filter_complex for `spec` (layers()). Inputs: 0 the picture, then the crawl, the
    flag and the sweep, each present in that order when the spec has it. Everything stays in
    yuv420p: the same graph in RGB cost 20 s of a 30 s clip's make."""
    parts = [_still_input(0, 'yuv420p') + '[b0]']
    n, cur = 1, 'b0'
    if 'crawl' in spec:
        parts.append(_still_input(n, 'yuv420p')
                     + f",crop=w={spec['crawl_visible']}:h={TICKER_H - TICKER_BORDER}:"
                     f"x='mod(n*{CRAWL_PX},{spec['crawl_width']})':y=0:exact=1[cr]")
        parts.append(f"[{cur}][cr]overlay=x={spec['crawl_x']}:y={spec['crawl_y']}[b1]")
        cur, n = 'b1', n + 1
    if 'flag' in spec:
        parts.append(_still_input(n, 'yuva420p') + '[fl]')
        # Moving right, as `d2-flag`'s background-position does.
        parts.append(f"[{cur}][fl]overlay=x='floor(mod(n*{spec['flag_step']:.6f},{FLAG_TILE}))-{FLAG_TILE}':"
                     f"y=0:eval=frame[b2]")
        cur, n = 'b2', n + 1
    parts.append(_still_input(n, 'yuva420p') + '[sw]')
    parts.append(f"[{cur}][sw]overlay=x='{sweep_expr(spec['sweep_left'], spec['shimmer_period'])}':y=0:"
                 f"eval=frame[v]")
    return ';\n'.join(parts)


def still_layers(screen, folder: str, pages: int = 1) -> list:
    """The quick still's one picture: the whole 1920x1080 frame at rest, the ticker's text, a
    field event's flag and, on the first of several Up next `pages`, the whole ring drawn where they
    start. Returns [path]."""
    picture, crawl_left = still(screen, (1, pages) if pages > 1 else None)
    if pages > 1:
        picture.paste(WHITE, (RING_X, RING_Y), _ring_mask(0, 255))
    if crawl_left is not None:
        f = font(600, CRAWL_SIZE)
        strip_h = TICKER_H - TICKER_BORDER
        top = TICKER_TOP + TICKER_BORDER
        d = ImageDraw.Draw(picture)
        d.rectangle((crawl_left, top, W, H), fill=TICKER_BG)
        crawl = Image.new('RGB', (W - crawl_left, strip_h), TICKER_BG)
        ImageDraw.Draw(crawl).text((0, _baseline((strip_h - sum(f.getmetrics())) / 2, f)), crawl_pass(screen),
                                   font=f, fill=WHITE, anchor='ls')
        picture.paste(crawl, (crawl_left, top))
    if _field_hero(screen):
        flag = _checker((W, 60), FLAG_TILE // 2, alpha=230)
        picture.paste(flag, (0, 0), flag)
    path = os.path.join(folder, 'still.png')
    picture.save(path)
    return [path]


def still_graph() -> str:
    return _still_input(0, 'yuv420p') + '[v]'


def layer_inputs(spec: dict) -> list:
    """The image paths filtergraph() reads, in its input order after the picture."""
    return [spec[k] for k in ('crawl', 'flag', 'sweep') if k in spec]


# ---------------------------------------------------------------------------
# An Up next channel: its pages, one after another, looped
# ---------------------------------------------------------------------------

def rotation_pages(pages) -> tuple:
    """The pages a Rotation's clip runs through: its own, repeated until the loop is at least
    PLAIN_LOOP_FRAMES, so a one-page channel's clip meets its seam no more often than a waiting
    screen's."""
    pages = tuple(pages)
    if not pages:
        raise ValueError('An Up next picture needs at least one page')
    reps = max(1, math.ceil(PLAIN_LOOP_FRAMES / (len(pages) * PAGE_FRAMES)))
    return pages * reps


def _ring_sheet(path: str):
    """Every frame of a page's countdown in one picture, RING_COLS to a row: one image read once,
    which rotation_graph() crops its way through."""
    sheet = Image.new('L', (RING_COLS * RING_D, math.ceil(PAGE_FRAMES / RING_COLS) * RING_D), 0)
    for n in range(PAGE_FRAMES):
        sheet.paste(_ring_mask(n / PAGE_FRAMES, 255), (n % RING_COLS * RING_D, n // RING_COLS * RING_D))
    ring = Image.new('RGBA', sheet.size, WHITE + (0,))
    ring.putalpha(sheet)
    ring.save(path)


def rotation_layers(pages, folder: str) -> dict:
    """Write an Up next clip's pictures into `folder`: each page's picture with its number, the
    flag strip when a page is a field event's, the countdown when there is more than one page, the
    sweep. Returns what rotation_graph() needs."""
    pages = tuple(pages)
    shown = rotation_pages(pages)
    frames = PAGE_FRAMES * len(shown)
    out = {'frames': frames, 'bases': [], 'flag_pages': []}
    drawn = {}
    for i, page in enumerate(shown):
        which = i % len(pages)
        if which not in drawn:
            picture, _left = still(page, (which + 1, len(pages)) if len(pages) > 1 else None)
            drawn[which] = os.path.join(folder, f'page{which}.png')
            picture.save(drawn[which])
        out['bases'].append(drawn[which])
        if _field_hero(page):
            out['flag_pages'].append(i)
    if len(pages) > 1:
        out['ring'] = os.path.join(folder, 'ring.png')
        _ring_sheet(out['ring'])
    _motion_layers(out, folder, flag=bool(out['flag_pages']))
    return out


def rotation_inputs(spec: dict) -> list:
    """The image paths rotation_graph() reads, in its input order: each page, then the flag and
    the ring when there is one, then the sweep."""
    return list(spec['bases']) + [spec[k] for k in ('flag', 'ring', 'sweep') if k in spec]


def rotation_graph(spec: dict) -> str:
    """The filter_complex for `spec` (rotation_layers()): each page held for PAGE_FRAMES and the
    pages joined in order, the countdown starting again with each, then one shimmer over the whole
    loop, so it runs on across a page turn and the loop's seam is the clip's own. A field event's
    page has the moving flag over it while it is up."""
    pages = len(spec['bases'])
    # Each page a finite loop of its one frame. concat's output is set back to 1/FPS before its
    # frames are numbered: in its own time base the numbers land at the clip's first instant,
    # and the encode's -r then fills all of it with the last page (measured, ffmpeg 7.1).
    parts = [f'[{i}:v]format=yuv420p,loop=loop={PAGE_FRAMES - 1}:size=1,settb=1/{FPS},setpts=N[p{i}]'
             for i in range(pages)]
    joined = ''.join(f'[p{i}]' for i in range(pages))
    parts.append(f'{joined}concat=n={pages}:v=1:a=0,settb=1/{FPS},setpts=N[b0]' if pages > 1 else '[p0]null[b0]')
    cur, n = 'b0', pages
    if 'flag' in spec:
        parts.append(_still_input(n, 'yuva420p') + '[fl]')
        on = '+'.join(f'between(n,{i * PAGE_FRAMES},{(i + 1) * PAGE_FRAMES - 1})' for i in spec['flag_pages'])
        parts.append(f"[{cur}][fl]overlay=x='floor(mod(n*{spec['flag_step']:.6f},{FLAG_TILE}))-{FLAG_TILE}':"
                     f"y=0:eval=frame:enable='{on}'[b1]")
        cur, n = 'b1', n + 1
    if 'ring' in spec:
        frame = f'mod(n,{PAGE_FRAMES})'
        parts.append(_still_input(n, 'yuva420p')
                     + f",crop=w={RING_D}:h={RING_D}:x='mod({frame},{RING_COLS})*{RING_D}':"
                     f"y='floor({frame}/{RING_COLS})*{RING_D}'[rg]")
        parts.append(f'[{cur}][rg]overlay=x={RING_X}:y={RING_Y}[b2]')
        cur, n = 'b2', n + 1
    parts.append(_still_input(n, 'yuva420p') + '[sw]')
    parts.append(f"[{cur}][sw]overlay=x='{sweep_expr(spec['sweep_left'], spec['shimmer_period'])}':y=0:"
                 f"eval=frame[v]")
    return ';\n'.join(parts)
