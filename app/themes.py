"""Themes: a person's one chosen theme, turned into the token values a page is drawn with.

A theme is the color half of style.css's :root given new values (design/standard.md 8). The
default look, ChannelBin Dark, IS style.css, so it writes nothing; every other theme is one
<style> written right after style.css in <head> by the server, so the first paint is already
in its colors and no script ever sets one. System writes ChannelBin Light inside
`@media (prefers-color-scheme: light)` and lets the browser pick.

The map from a base16 scheme's sixteen colors to the tokens lives here and nowhere else: the
theme dialog previews by asking the server (`/api/theme/preview`) rather than carrying a copy
of it in JavaScript. It is used as it comes - no contrast check, badge or nudge for any theme
(dev/changelog/2009). Ported from mockup 99 (dev/changelog/2010).

The choice is one `user_prefs` row (`PREF_KEY`) holding the theme id, an optional accent, a
person's own seven colors and any base16 scheme they pasted. Every color in it is checked
against `#rrggbb` when it is read, and the CSS is built only from colors the map computed, so
a hand-edited row can never put markup into the page's <style>.
"""
import functools
import json
import logging
import math
import os
import re

import yaml

log = logging.getLogger(__name__)

PREF_KEY = 'theme'

SYSTEM = 'system'
SYSTEM_NAME = 'System'      # what the dialog and Settings call it
DARK = 'channelbin-dark'
LIGHT_ID = 'channelbin-light'
OWN = 'own'

_HERE = os.path.dirname(os.path.abspath(__file__))
_STYLE_CSS = os.path.join(_HERE, '..', 'static', 'css', 'style.css')
_SCHEME_DIR = os.path.join(_HERE, 'base16')

# The shipped base16 schemes, in the order the dialog lists them (dark ones first): files in
# app/base16/, from tinted-theming/schemes (MIT, app/base16/LICENSE).
SCHEME_IDS = (
    'tomorrow-night', 'gruvbox-dark-medium', 'nord', 'dracula', 'catppuccin-mocha',
    'tokyo-night-dark', 'everforest', 'solarized-dark',
    'one-light', 'github', 'catppuccin-latte', 'solarized-light', 'rose-pine-dawn',
)

BASE_KEYS = tuple(f'base0{d}' for d in '0123456789ABCDEF')

# A person's own colors: the seven a theme is drawn from, everything else worked out by the map.
OWN_KEYS = ('page', 'card', 'text', 'accent', 'ok', 'warn', 'bad')

# A person may paste only so many schemes; the row holds them all and is written into nothing
# but this module's own map.
MAX_SCHEMES = 50

_HEX = re.compile(r'#[0-9a-fA-F]{6}')
_USER_ID = re.compile(r'user-[0-9]{1,6}')


# ---------- Color ----------

def _hex2rgb(h):
    x = h.strip().lstrip('#')
    if len(x) == 3:
        x = ''.join(c + c for c in x)
    return [int(x[i:i + 2], 16) for i in (0, 2, 4)]


def _rgb2hex(c):
    # Rounds half up, as the mockup's Math.round did, so a value never differs by one.
    return '#' + ''.join(f'{max(0, min(255, math.floor(v + 0.5))):02x}' for v in c)


def mix(a, b, t):
    x, y = _hex2rgb(a), _hex2rgb(b)
    return _rgb2hex([v + (y[i] - v) * t for i, v in enumerate(x)])


def _parse_color(s):
    v = s.strip()
    if v.startswith('#'):
        return _hex2rgb(v), 1.0
    m = re.search(r'rgba?\(([^)]+)\)', v)
    if not m:
        return None
    p = [float(x) for x in m.group(1).split(',')]
    return p[:3], (p[3] if len(p) > 3 else 1.0)


def _over(top, bottom):
    """`top` (a hex or an rgba) laid over the solid `bottom`, as one hex."""
    rgb, a = _parse_color(top)
    b = _hex2rgb(bottom)
    return _rgb2hex([v * a + b[i] * (1 - a) for i, v in enumerate(rgb)])


def _lum(h):
    def ch(v):
        s = v / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(v) for v in _hex2rgb(h))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    x, y = _lum(a), _lum(b)
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)


def _rgb_str(h):
    return ','.join(str(v) for v in _hex2rgb(h))


def _num(a):
    return f'{a:g}'


def _rgba(h, a):
    return f'rgba({_rgb_str(h)},{_num(a)})'


def _reach(fg, bg, need, toward):
    """The first step from `fg` toward `toward` at which it reads `need`:1 on `bg`. This is the
    map's own step (a fill under white, a word on its tint), not a check on the result."""
    for i in range(26):
        c = mix(fg, toward, i / 25)
        if contrast(c, bg) >= need:
            return c
    return mix(fg, toward, 1)


def resolve(tokens, key, on=None):
    """A token's color as a hex, through any var(--x) it names; an rgba is laid over `on`."""
    v = tokens.get(key)
    for _ in range(5):
        m = re.fullmatch(r'var\(--([a-z0-9-]+)\)', v or '')
        if not m:
            break
        v = tokens.get(m.group(1))
    if not v:
        return None
    v = v.strip()
    if v.startswith('#'):
        return v
    return _over(v, on or resolve(tokens, 'bg1'))


def is_dark(tokens):
    return _lum(resolve(tokens, 'bg1')) < _lum(resolve(tokens, 'text'))


# ---------- The token sets ----------

@functools.lru_cache(maxsize=1)
def navy_tokens():
    """Every color token in style.css's :root - ChannelBin Dark - read, never copied, so the
    map and the default look cannot drift apart."""
    with open(_STYLE_CSS, encoding='utf-8') as fh:
        css = fh.read()
    root = css[css.index(':root {'):]
    root = root[:root.index('\n}\n')]
    root = re.sub(r'/\*.*?\*/', '', root, flags=re.S)
    pairs = [(k, v.strip()) for k, v in re.findall(r'--([a-z0-9-]+):\s*([^;]+);', root)]
    out = {}
    for k, v in pairs:
        if re.search(r'#[0-9a-fA-F]{3,8}\b|rgba?\(', v) or k.endswith('-rgb'):
            out[k] = v
    # An alias of a color (--band-great: var(--ok)) is a color too; one of a size is not.
    for k, v in pairs:
        m = re.fullmatch(r'var\(--([a-z0-9-]+)\)', v)
        if m and m.group(1) in out:
            out[k] = v
    return out


def color_keys():
    return tuple(navy_tokens())


# ChannelBin Light, drawn by hand on the same names and rules as navy: every status's -solid
# carries white at 4.5:1 or better, every -text reads on its own tint over a card.
LIGHT = {
    'bg0': '#eef2f8', 'bg-side': '#f7f9fc', 'bg1': '#ffffff', 'bg2': '#f3f6fb', 'bg3': '#e7edf6',
    'border': '#c3cddd', 'border-soft': '#dfe5ee', 'text': '#152033', 'text-muted': '#4a5870',
    'text-faint': '#6a778e',
    'logo-tile': '#eef2f8', 'on-logo-tile': '#23304a', 'tooltip-bg': '#ffffff',
    'accent': '#2563eb', 'accent-rgb': '37,99,235', 'accent-soft': 'rgba(37,99,235,.10)',
    'accent-text': '#1e40af', 'accent-hover': '#1d4ed8', 'accent-solid': '#2563eb', 'on-solid': '#ffffff',
    'ok': '#15803d', 'ok-rgb': '21,128,61', 'ok-solid': '#15803d', 'ok-soft': 'rgba(22,163,74,.12)',
    'ok-text': '#14532d',
    'warn': '#b45309', 'warn-rgb': '180,83,9', 'warn-solid': '#b45309', 'warn-soft': 'rgba(245,158,11,.16)',
    'warn-text': '#78350f',
    # 'bad' is the danger button's words on its bg2 fill: 4.6:1 (the brighter #dc2626 was 4.46).
    'bad': '#d92323', 'bad-rgb': '217,35,35', 'bad-solid': '#c81e1e', 'bad-soft': 'rgba(217,35,35,.10)',
    'bad-text': '#991b1b',
    'info': '#2563eb', 'info-rgb': '37,99,235', 'info-solid': '#1d4ed8', 'info-soft': 'rgba(37,99,235,.10)',
    'info-text': '#1e40af',
    'live': '#d92323', 'live-solid': '#c81e1e',
    'neutral': '#5b6880', 'neutral-solid': '#4a5568', 'neutral-soft': 'rgba(91,104,128,.12)',
    'band-great': 'var(--ok)', 'band-great-soft': 'var(--ok-soft)',
    'band-good': '#4d7c0f', 'band-good-soft': 'rgba(101,163,13,.14)',
    'band-fair': '#c2410c', 'band-fair-soft': 'rgba(234,88,12,.12)',
    'band-poor': 'var(--bad)', 'band-poor-soft': 'var(--bad-soft)',
    'tile-blue': 'rgba(37,99,235,.11)', 'tile-blue-fg': '#1d4ed8',
    'tile-green': 'rgba(22,163,74,.12)', 'tile-green-fg': '#15803d',
    'tile-violet': 'rgba(124,58,237,.11)', 'tile-violet-fg': '#6d28d9',
    'tile-amber': 'rgba(217,119,6,.13)', 'tile-amber-fg': '#b45309',
    'tile-teal': 'rgba(13,148,136,.12)', 'tile-teal-fg': '#0f766e',
    'tile-rose': 'rgba(219,39,119,.11)', 'tile-rose-fg': '#be185d',
    'shadow-card': '0 1px 2px rgba(15,23,42,.06), 0 6px 18px rgba(15,23,42,.06)',
    'shadow-pop': '0 12px 32px rgba(15,23,42,.16)',
    'shadow-dialog': '0 20px 60px rgba(15,23,42,.24)',
    'shadow-bar': '0 -4px 16px rgba(15,23,42,.08)',
    'bg-over': '#e0e9fc', 'over-edge': '#7498e4', 'scrim': 'rgba(15,23,42,.45)',
    'purple': '#7c3aed', 'purple-rgb': '124,58,237', 'purple-solid': '#6d28d9',
    'purple-soft': 'rgba(124,58,237,.10)', 'purple-text': '#5b21b6',
}

_TILES = (('blue', 'D'), ('green', 'B'), ('violet', 'E'), ('amber', 'A'), ('teal', 'C'), ('rose', 'F'))


def _family(T, name, c, soft_a, dark):
    """One status's four shades from its bare color: a tint, white text on its fill, a word on
    its tint over a card."""
    navy = navy_tokens()
    T[name] = c
    if f'{name}-rgb' in navy:
        T[f'{name}-rgb'] = _rgb_str(c)
    if f'{name}-soft' in navy:
        T[f'{name}-soft'] = _rgba(c, soft_a)
    T[f'{name}-solid'] = _reach(c, '#ffffff', 4.5, '#000000')
    if f'{name}-text' in navy:
        T[f'{name}-text'] = _reach(c, _over(T[f'{name}-soft'], T['bg1']), 7,
                                   '#ffffff' if dark else '#000000')


def derive(p):
    """The map from a base16 scheme's sixteen colors to the tokens (design/standard.md 8)."""
    def B(n):
        return p[f'base0{str(n).upper()}']
    dark = _lum(B(0)) < _lum(B(5))
    page, card = B(0), B(1)
    # A light scheme's cards are the lighter of its two backgrounds.
    if not dark and _lum(B(1)) < _lum(B(0)):
        page, card = B(1), B(0)
    sel = B(2)
    T = {
        'bg0': page, 'bg1': card, 'bg-side': mix(page, card, 0.5), 'bg2': mix(card, sel, 0.5), 'bg3': sel,
        'border-soft': sel, 'border': B(3),
        'text': B(5), 'text-muted': B(4), 'text-faint': mix(B(3), B(4), 0.5),
    }
    fgs = [B(n) for n in range(8)]
    T['logo-tile'] = functools.reduce(lambda a, c: c if _lum(c) > _lum(a) else a, fgs)
    T['on-logo-tile'] = functools.reduce(lambda a, c: c if _lum(c) < _lum(a) else a, fgs)
    T['tooltip-bg'] = mix(page, '#000000', 0.45) if dark else card
    T['on-solid'] = '#ffffff'
    ext = '#ffffff' if dark else '#000000'
    _family(T, 'accent', B('D'), 0.15, dark)
    T['accent-hover'] = mix(B('D'), ext, 0.15)
    _family(T, 'ok', B('B'), 0.15, dark)
    _family(T, 'warn', B('A'), 0.15, dark)
    _family(T, 'bad', B(8), 0.15, dark)
    _family(T, 'info', B('C'), 0.15, dark)
    _family(T, 'purple', B('E'), 0.15, dark)
    T['live'] = T['bad']
    T['live-solid'] = T['bad-solid']
    _family(T, 'neutral', T['text-muted'], 0.14, dark)
    T['band-great'] = 'var(--ok)'
    T['band-great-soft'] = 'var(--ok-soft)'
    T['band-poor'] = 'var(--bad)'
    T['band-poor-soft'] = 'var(--bad-soft)'
    T['band-good'] = mix(B('B'), B('A'), 0.5)
    T['band-good-soft'] = _rgba(T['band-good'], 0.14)
    T['band-fair'] = B(9)
    T['band-fair-soft'] = _rgba(B(9), 0.14)
    for tone, n in _TILES:
        T[f'tile-{tone}'] = _rgba(B(n), 0.15)
        T[f'tile-{tone}-fg'] = _reach(mix(B(n), ext, 0.15), _over(T[f'tile-{tone}'], card), 4.5, ext)
    shadows = navy_tokens() if dark else LIGHT
    for k in navy_tokens():
        if k.startswith('shadow-') or k == 'scrim':
            T[k] = shadows[k]
    return lift(T)


def lift(T):
    """The surface and edge of anything that opens over a page, from the theme's own colors.
    The surface starts from a menu's shade (a dark theme) or a card's (a light one) and steps
    toward the accent until it is at least `_LIFT_APART` from the page, the cards and a band,
    so it stands out in every theme rather than in the two drawn by hand; the edge is half way
    from a control's edge to the accent. Worked out again whenever the accent changes
    (design/standard.md 2.2 and 8, dev/changelog/2195)."""
    base = resolve(T, 'bg2' if is_dark(T) else 'bg1')
    accent = resolve(T, 'accent')
    grounds = [resolve(T, k) for k in ('bg0', 'bg1', 'bg2')]
    for i in range(5, 21):
        c = mix(base, accent, i / 50)
        if min(_apart(c, g) for g in grounds) >= _LIFT_APART:
            break
    T['bg-over'] = c
    T['over-edge'] = mix(resolve(T, 'border'), accent, 0.5)
    return T


# How far apart, as a distance between two colors' red, green and blue, the surface of what
# opens over a page stays from the page, a card and a band. Navy's first step clears it, so
# style.css's value is the map's.
_LIFT_APART = 16


def _apart(a, b):
    return math.dist(_hex2rgb(a), _hex2rgb(b))


def synth(c):
    """A person's own seven colors, filled out to sixteen so the same map does the rest."""
    dark = _lum(c['card']) < _lum(c['text'])
    ext = '#ffffff' if dark else '#000000'
    return {
        'base00': c['page'], 'base01': c['card'], 'base02': mix(c['card'], c['text'], 0.1),
        'base03': mix(c['card'], c['text'], 0.32), 'base04': mix(c['card'], c['text'], 0.62),
        'base05': c['text'], 'base06': mix(c['text'], ext, 0.3), 'base07': mix(c['text'], ext, 0.6),
        'base08': c['bad'], 'base09': mix(c['bad'], c['warn'], 0.5), 'base0A': c['warn'],
        'base0B': c['ok'], 'base0C': mix(c['accent'], c['ok'], 0.5), 'base0D': c['accent'],
        'base0E': mix(c['accent'], c['bad'], 0.45), 'base0F': mix(c['bad'], c['card'], 0.3),
    }


def _with_accent(T, hexc):
    dark = is_dark(T)
    _family(T, 'accent', hexc, 0.15, dark)
    T['accent-hover'] = mix(hexc, '#ffffff' if dark else '#000000', 0.15)
    return lift(T)


def own_default():
    """A person's own colors before they change any: ChannelBin Dark's."""
    navy = navy_tokens()
    return {'page': navy['bg0'], 'card': navy['bg1'], 'text': navy['text'], 'accent': navy['accent'],
            'ok': navy['ok'], 'warn': navy['warn'], 'bad': navy['bad']}


# ---------- The schemes ----------

def credit(author):
    """A scheme's author as a person reads it: no addresses (the full line is the tooltip)."""
    s = re.sub(r'\s*\((?:https?://|[^)]*@)[^)]*\)', '', str(author or ''))
    s = re.sub(r'\s*<[^>]*>', '', s).strip()
    m = re.match(r'^https?://github\.com/([^/]+)', s)
    if m:
        s = m.group(1)
    return re.sub(r',\s*$', '', s) or 'base16'


class SchemeError(ValueError):
    """A pasted scheme that cannot be used, with the sentence a person reads."""


#: The longest pasted scheme read. The bundled ones are under 1 KB.
SCHEME_TEXT_MAX = 16 * 1024


def parse_scheme(text):
    """A base16 scheme from its YAML: spec 0.11's `name` and `palette:` block, or the older
    flat `scheme:` / `base00: "1d1f21"` layout. Returns {name, author, palette}; a scheme
    missing any of the sixteen colors is refused, naming them."""
    if not isinstance(text, str) or not text.strip():
        raise SchemeError('Paste a scheme first.')
    # A few lines of YAML aliases nested can describe gigabytes. Loading them is cheap (each
    # alias is the same object again); writing one out is not, so only a value that is
    # itself text or a number is ever turned into text below.
    if len(text) > SCHEME_TEXT_MAX:
        raise SchemeError('That is not YAML a scheme could be read from.')
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise SchemeError('That is not YAML a scheme could be read from.')
    if not isinstance(data, dict):
        raise SchemeError('That is not YAML a scheme could be read from.')
    src = data.get('palette') if isinstance(data.get('palette'), dict) else data
    palette, missing = {}, []
    for key in BASE_KEYS:
        raw = src.get(key, src.get(key.lower()))
        val = str(raw).strip() if isinstance(raw, (str, int)) else ''
        if not val.startswith('#'):
            val = '#' + val
        if _HEX.fullmatch(val):
            palette[key] = val.lower()
        else:
            missing.append(key)
    if missing:
        found = len(BASE_KEYS) - len(missing)
        raise SchemeError(f'That has {found} of the 16 colors. Missing: {", ".join(missing)}.')
    def words(value):
        return str(value).strip() if isinstance(value, (str, int, float)) else ''

    name = words(data.get('name') or data.get('scheme'))[:80]
    author = words(data.get('author'))[:200]
    return {'name': name, 'author': author, 'palette': palette}


@functools.lru_cache(maxsize=1)
def shipped_schemes():
    """The base16 schemes ChannelBin ships, in the dialog's order."""
    out = []
    for sid in SCHEME_IDS:
        with open(os.path.join(_SCHEME_DIR, f'{sid}.yaml'), encoding='utf-8') as fh:
            s = parse_scheme(fh.read())
        out.append({'id': sid, **s})
    return tuple(out)


def _kind(palette):
    return 'dark' if _lum(palette['base00']) < _lum(palette['base05']) else 'light'


# ---------- A person's choice ----------

def default_choice():
    return {'theme': SYSTEM, 'accent': '', 'own': own_default(), 'schemes': []}


def _hex_or_none(v):
    return v.lower() if isinstance(v, str) and _HEX.fullmatch(v) else None


def normalize(raw):
    """A stored or posted choice, with everything that cannot be used dropped. Returns
    (choice, problems): `problems` names each part dropped in words a person reads, so a
    reader can log it and a route can refuse it. Never raises, whatever JSON it is given:
    the context processor calls it on every page."""
    choice = default_choice()
    problems = []
    if raw is None:
        return choice, problems
    if not isinstance(raw, dict):
        return choice, ['the choice as a whole']
    accent = raw.get('accent') or ''
    if accent:
        if _hex_or_none(accent):
            choice['accent'] = accent.lower()
        else:
            problems.append('the accent')
    own = raw.get('own')
    if isinstance(own, dict):
        for k in OWN_KEYS:
            if k in own:
                v = _hex_or_none(own[k])
                if v:
                    choice['own'][k] = v
                else:
                    problems.append(f'your own {k} color')
    elif own is not None:
        problems.append('your own colors')
    schemes = raw.get('schemes') or []
    if not isinstance(schemes, list):
        problems.append('the pasted schemes')
        schemes = []
    seen = set()
    for s in schemes[:MAX_SCHEMES]:
        sid = s.get('id') if isinstance(s, dict) else None
        pal = s.get('palette') if isinstance(s, dict) else None
        if (not isinstance(sid, str) or not _USER_ID.fullmatch(sid) or sid in seen
                or not isinstance(pal, dict)
                or not all(_hex_or_none(pal.get(k)) for k in BASE_KEYS)):
            problems.append('a pasted scheme')
            continue
        seen.add(sid)
        choice['schemes'].append({
            'id': sid,
            'name': str(s.get('name') or '').strip()[:80] or f'Your scheme {sid[5:]}',
            'author': str(s.get('author') or '').strip()[:200],
            'palette': {k: pal[k].lower() for k in BASE_KEYS},
        })
    if len(schemes) > MAX_SCHEMES:
        problems.append(f'the pasted schemes past the first {MAX_SCHEMES}')
    theme = raw.get('theme') or SYSTEM
    known = {SYSTEM, DARK, LIGHT_ID, OWN} | set(SCHEME_IDS) | seen
    if isinstance(theme, str) and theme in known:
        choice['theme'] = theme
    else:
        problems.append('the theme picked')
    return choice, problems


def tokens_for(choice, theme_id=None):
    """A theme's whole token set (System as ChannelBin Dark), with the accent laid over it."""
    tid = theme_id or choice['theme']
    if tid in (SYSTEM, DARK):
        T = dict(navy_tokens())
    elif tid == LIGHT_ID:
        T = dict(LIGHT)
    elif tid == OWN:
        T = derive(synth(choice['own']))
    else:
        pal = next((s['palette'] for s in shipped_schemes() + tuple(choice['schemes'])
                    if s['id'] == tid), None)
        T = derive(pal) if pal else dict(navy_tokens())
    if choice['accent']:
        _with_accent(T, choice['accent'])
    return T


def _block(T, scheme):
    lines = [f'  --{k}: {T[k]};' for k in color_keys()]
    lines.append(f'  --color-scheme: {scheme};')
    return ':root {\n' + '\n'.join(lines) + '\n}\n'


def _css(choice):
    if choice['theme'] == SYSTEM:
        dark = tokens_for(choice, DARK)
        out = '' if dark == navy_tokens() else _block(dark, 'dark')
        light = tokens_for(choice, LIGHT_ID)
        return out + '@media (prefers-color-scheme: light) {\n' + _block(light, 'light') + '}\n'
    T = tokens_for(choice)
    if T == navy_tokens():
        return ''
    return _block(T, 'dark' if is_dark(T) else 'light')


@functools.lru_cache(maxsize=64)
def _css_cached(key):
    return _css(json.loads(key))


def css_for(choice):
    """The <style> text a page carries for this choice, cached per choice. Empty for
    ChannelBin Dark, which is style.css itself."""
    return _css_cached(json.dumps(choice, sort_keys=True))


@functools.lru_cache(maxsize=16)
def _clean_row(value):
    """A stored row's text, read and cleaned once per distinct value: every page reads the
    row, so a bad one warns once rather than on every page."""
    raw = None
    if value:
        try:
            raw = json.loads(value)
        except ValueError:
            log.warning('The stored theme is not valid JSON - using System.')
    choice, problems = normalize(raw)
    if problems:
        log.warning('The stored theme had parts that cannot be used, dropped: %s.', ', '.join(problems))
    return json.dumps(choice)


def stored_choice():
    """The person's choice from user_prefs, cleaned. A row that cannot be read, or a part of
    one, falls back to the default with a warning naming what was dropped."""
    from .database import UserPref, db
    row = db.session.get(UserPref, PREF_KEY)
    return json.loads(_clean_row(row.value if row else None))


# ---------- What the dialog draws ----------

_PICTURE_KEYS = ('bg0', 'bg-side', 'bg1', 'border-soft', 'text', 'text-muted',
                 'accent-solid', 'ok-solid', 'warn-solid', 'bad-solid')


def _picture(T):
    return {k: resolve(T, k) for k in _PICTURE_KEYS}


def _own_from(T):
    return {'page': resolve(T, 'bg0'), 'card': resolve(T, 'bg1'), 'text': resolve(T, 'text'),
            'accent': resolve(T, 'accent'), 'ok': resolve(T, 'ok'), 'warn': resolve(T, 'warn'),
            'bad': resolve(T, 'bad')}


def catalog(choice):
    """Every theme the dialog lists for this choice, each with its small picture (drawn with
    the choice's accent), plus the CSS that previews the choice on the page."""
    def entry(tid, name, by, author='', kind=None):
        T = tokens_for(choice, tid)
        return {'id': tid, 'name': name, 'by': by, 'author': author,
                'kind': kind or ('dark' if is_dark(T) else 'light'), 'picture': _picture(T)}
    themes = [
        {**entry(SYSTEM, SYSTEM_NAME, 'ChannelBin'), 'kind': 'system',
         'picture_light': _picture(tokens_for(choice, LIGHT_ID))},
        entry(DARK, 'ChannelBin Dark', 'ChannelBin'),
        entry(LIGHT_ID, 'ChannelBin Light', 'ChannelBin'),
    ]
    shipped = [entry(s['id'], s['name'], credit(s['author']), s['author'], _kind(s['palette']))
               for s in shipped_schemes()]
    themes += [t for t in shipped if t['kind'] == 'dark'] + [t for t in shipped if t['kind'] == 'light']
    themes.append({**entry(OWN, 'Your own', 'you'), 'yours': True})
    for s in choice['schemes']:
        themes.append({**entry(s['id'], s['name'], 'you', s['author'], _kind(s['palette'])), 'yours': True})
    start_from = DARK if choice['theme'] in (OWN, SYSTEM) else choice['theme']
    return {
        'choice': choice,
        'themes': themes,
        'css': css_for(choice),
        'max_schemes': MAX_SCHEMES,
        'own_from': {'id': start_from, 'name': next(t['name'] for t in themes if t['id'] == start_from),
                     'colors': _own_from(tokens_for(choice, start_from))},
    }
