"""Themes (app/themes.py, app/routes/theme.py; design/standard.md 8; dev/changelog/2011): a
person's one theme, written into <head> by the server so the first paint is in its colors.

Each assertion is a thing that would break quietly:
  * The map's token set is style.css's color set, read from it, so a token added to style.css
    is one every theme writes (or the page keeps navy's value for it under a light theme).
  * Every theme writes every token, as a value a browser can read.
  * The map's own steps hold: a status's -solid carries white at 4.5:1, a light scheme's cards
    are the lighter of its two backgrounds, the logo tile is the lightest color.
  * ChannelBin Dark writes nothing (style.css is the theme); System writes ChannelBin Light
    inside the light media query and nothing else unless an accent is set.
  * A stored choice is cleaned on read: anything that is not #rrggbb, an unknown theme, a
    pasted scheme missing colors never reaches the page, and nothing a person typed can put
    markup into the <style>.
  * The routes: save refuses what cannot be read, a pasted scheme names what it is missing,
    and both base16 layouts are read.

  python3 -m unittest tests.test_themes
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import make_test_app  # noqa: E402
from app import db, themes  # noqa: E402
from app.database import UserPref  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_VALUE = re.compile(r'#[0-9a-f]{6}|rgba\([0-9]{1,3},[0-9]{1,3},[0-9]{1,3},[0-9.]+\)|[0-9]{1,3},[0-9]{1,3},[0-9]{1,3}'
                    r'|var\(--[a-z0-9-]+\)')

NORD = """system: "base16"
name: "Nord"
author: "arcticicestudio"
variant: "dark"
palette:
  base00: "#2E3440"
  base01: "#3B4252"
  base02: "#434C5E"
  base03: "#4C566A"
  base04: "#D8DEE9"
  base05: "#E5E9F0"
  base06: "#ECEFF4"
  base07: "#8FBCBB"
  base08: "#BF616A"
  base09: "#D08770"
  base0A: "#EBCB8B"
  base0B: "#A3BE8C"
  base0C: "#88C0D0"
  base0D: "#81A1C1"
  base0E: "#B48EAD"
  base0F: "#5E81AC"
"""

# The older layout: flat keys, no '#', `scheme:` for the name.
OLD_LAYOUT = """scheme: "Old Style"
author: "someone"
""" + ''.join(f'base0{d}: "{c}"\n' for d, c in zip(
    '0123456789ABCDEF',
    ['fafafa', 'f0f0f1', 'e5e5e6', 'a0a1a7', '696c77', '383a42', '202227', '090a0b',
     'ca1243', 'd75f00', 'c18401', '50a14f', '0184bc', '4078f2', 'a626a4', '986801']))


def _palette(name):
    return next(s['palette'] for s in themes.shipped_schemes() if s['id'] == name)


class TokenSetTests(unittest.TestCase):
    def test_the_color_set_is_read_from_style_css(self):
        """A color token added to style.css's :root is one the map must write: the set is read
        from the file, never a copy that could miss it."""
        with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as fh:
            root = fh.read().split(':root {', 1)[1].split('\n}\n', 1)[0]
        for name in ('bg0', 'text', 'accent-solid', 'on-solid', 'shadow-dialog', 'band-great', 'purple-text'):
            self.assertIn(f'--{name}:', root)
            self.assertIn(name, themes.color_keys())
        self.assertNotIn('radius', themes.color_keys())
        self.assertNotIn('color-scheme', themes.color_keys())

    def test_every_theme_writes_every_token_as_a_color(self):
        sets = {'light': themes.LIGHT, 'own': themes.derive(themes.synth(themes.own_default()))}
        sets.update({s['id']: themes.derive(s['palette']) for s in themes.shipped_schemes()})
        for name, T in sets.items():
            with self.subTest(theme=name):
                self.assertEqual(set(T), set(themes.color_keys()))
                for k, v in T.items():
                    if k.startswith('shadow-'):
                        continue
                    self.assertTrue(_VALUE.fullmatch(v), f'--{k}: {v}')

    def test_thirteen_schemes_ship_each_with_its_author(self):
        shipped = themes.shipped_schemes()
        self.assertEqual([s['id'] for s in shipped], list(themes.SCHEME_IDS))
        self.assertEqual(len(shipped), 13)
        for s in shipped:
            self.assertTrue(s['name'] and s['author'], s['id'])
        self.assertTrue(os.path.exists(os.path.join(REPO, 'app', 'base16', 'LICENSE')))


class LightDangerButtonTests(unittest.TestCase):
    def test_a_danger_buttons_words_read_on_its_fill(self):
        """dev/docs/BUGS.md 2026-12-26: `.btn-danger` is `--bad` words on the button's
        `--bg2` fill, and ChannelBin Light's read 4.46:1, under the 4.5 for text."""
        light = themes.LIGHT
        self.assertGreaterEqual(themes.contrast(light['bad'], light['bg2']), 4.5)
        self.assertEqual(light['bad-rgb'], ','.join(str(v) for v in themes._hex2rgb(light['bad'])))
        self.assertIn(light['bad-rgb'], light['bad-soft'])
        self.assertEqual(light['live'], light['bad'])
        with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as fh:
            css = fh.read()
        self.assertIn('.btn-danger { color: var(--bad); }', css)
        self.assertRegex(css, r'\.btn \{[^}]*background: var\(--bg2\)')


class MapTests(unittest.TestCase):
    def test_a_fill_carries_white(self):
        for s in themes.shipped_schemes():
            T = themes.derive(s['palette'])
            for fam in ('accent', 'ok', 'warn', 'bad', 'info', 'purple', 'neutral'):
                with self.subTest(scheme=s['id'], family=fam):
                    self.assertGreaterEqual(themes.contrast(T[f'{fam}-solid'], '#ffffff'), 4.5)

    def test_a_light_schemes_cards_are_the_lighter_background(self):
        """Catppuccin Latte's base01 is darker than its base00: the cards take base00."""
        p = _palette('catppuccin-latte')
        T = themes.derive(p)
        self.assertEqual(T['bg1'], p['base00'])
        self.assertEqual(T['bg0'], p['base01'])
        # A dark scheme keeps the order base16 gives.
        n = _palette('nord')
        self.assertEqual(themes.derive(n)['bg0'], n['base00'])

    def test_the_logo_tile_is_the_lightest_color(self):
        """Nord's base07 is a teal; the tile is its lightest of base00-07, base06."""
        n = _palette('nord')
        T = themes.derive(n)
        self.assertEqual(T['logo-tile'], n['base06'])
        self.assertEqual(T['on-logo-tile'], n['base00'])

    def test_text_on_a_fill_is_white_in_every_theme(self):
        for s in themes.shipped_schemes():
            self.assertEqual(themes.derive(s['palette'])['on-solid'], '#ffffff')

    def test_known_values(self):
        """Values the approved mockup drew (mockup 99's derive), pinned."""
        T = themes.derive(_palette('nord'))
        self.assertEqual((T['bg0'], T['bg1'], T['bg2'], T['accent'], T['ok-soft']),
                         ('#2e3440', '#3b4252', '#3f4758', '#81a1c1', 'rgba(163,190,140,0.15)'))

    def test_an_accent_replaces_only_the_accent(self):
        """The accent's shades and the surface worked out from it (lift()) move; nothing else."""
        base = themes.tokens_for(themes.default_choice(), themes.LIGHT_ID)
        accent = themes.tokens_for({**themes.default_choice(), 'accent': '#ec4899'}, themes.LIGHT_ID)
        changed = {k for k in base if base[k] != accent[k]}
        self.assertTrue(changed)
        self.assertTrue(all(k.startswith('accent') or k in ('bg-over', 'over-edge') for k in changed), changed)


def _every_theme():
    sets = {'dark': themes.tokens_for(themes.default_choice(), themes.DARK),
            'light': themes.tokens_for(themes.default_choice(), themes.LIGHT_ID),
            'own': themes.derive(themes.synth(themes.own_default())),
            'dark + pink accent': themes.tokens_for({**themes.default_choice(), 'accent': '#ec4899'},
                                                    themes.DARK)}
    sets.update({s['id']: themes.derive(s['palette']) for s in themes.shipped_schemes()})
    return sets


class OverSurfaceTests(unittest.TestCase):
    """What opens over a page (a sheet, a menu, a dialog, a chip's list) stands out from the page
    under it in every theme, not only the two drawn by hand (dev/changelog/2195)."""

    def test_the_surface_is_apart_from_the_page_a_card_and_a_band_in_every_theme(self):
        for name, T in _every_theme().items():
            with self.subTest(theme=name):
                over = T['bg-over']
                for ground in ('bg0', 'bg1', 'bg2'):
                    self.assertGreaterEqual(themes._apart(over, themes.resolve(T, ground)),
                                            themes._LIFT_APART, f'--bg-over {over} against --{ground}')

    def test_the_hand_drawn_values_are_the_maps(self):
        """style.css's navy value and ChannelBin Light's are what lift() works out, so a change
        to the rule cannot leave the default look behind."""
        for T in (dict(themes.navy_tokens()), dict(themes.LIGHT)):
            lifted = themes.lift(dict(T))
            self.assertEqual((T['bg-over'], T['over-edge']), (lifted['bg-over'], lifted['over-edge']))

    def test_an_accent_moves_the_surface_with_it(self):
        base = themes.tokens_for(themes.default_choice(), themes.DARK)
        pink = themes.tokens_for({**themes.default_choice(), 'accent': '#ec4899'}, themes.DARK)
        self.assertNotEqual(base['bg-over'], pink['bg-over'])
        self.assertEqual(pink['over-edge'], themes.mix(pink['border'], '#ec4899', 0.5))


class CssTests(unittest.TestCase):
    def test_channelbin_dark_writes_nothing(self):
        self.assertEqual(themes.css_for({**themes.default_choice(), 'theme': themes.DARK}), '')

    def test_system_writes_light_inside_the_media_query_only(self):
        css = themes.css_for(themes.default_choice())
        self.assertTrue(css.startswith('@media (prefers-color-scheme: light) {'), css[:80])
        self.assertIn('--bg0: #eef2f8;', css)
        self.assertIn('--color-scheme: light;', css)
        self.assertEqual(css.count(':root {'), 1)

    def test_system_with_an_accent_writes_the_dark_set_too(self):
        css = themes.css_for({**themes.default_choice(), 'accent': '#ec4899'})
        self.assertTrue(css.startswith(':root {'))
        self.assertIn('--color-scheme: dark;', css.split('@media')[0])

    def test_any_other_theme_writes_one_set(self):
        css = themes.css_for({**themes.default_choice(), 'theme': 'solarized-light'})
        self.assertNotIn('@media', css)
        self.assertEqual(css.count(':root {'), 1)
        self.assertIn('--color-scheme: light;', css)


class NormalizeTests(unittest.TestCase):
    def test_nothing_stored_is_system(self):
        choice, problems = themes.normalize(None)
        self.assertEqual(choice['theme'], themes.SYSTEM)
        self.assertEqual(problems, [])

    def test_a_hostile_value_never_reaches_the_page(self):
        raw = {'theme': 'own', 'accent': 'red;}</style><script>alert(1)</script>',
               'own': {'page': '#000000;} body{display:none', 'text': '#ffffff'},
               'schemes': [{'id': 'user-1', 'name': '</style><script>x</script>', 'palette': {'base00': 'x'}}]}
        choice, problems = themes.normalize(raw)
        self.assertEqual(choice['accent'], '')
        self.assertEqual(choice['own']['page'], themes.own_default()['page'])
        self.assertEqual(choice['schemes'], [])
        self.assertEqual(problems, ['the accent', 'your own page color', 'a pasted scheme'])
        css = themes.css_for(choice)
        self.assertNotIn('<', css)
        self.assertNotIn('display', css)

    def test_an_unknown_theme_is_system(self):
        choice, problems = themes.normalize({'theme': 'not-a-theme'})
        self.assertEqual(choice['theme'], themes.SYSTEM)
        self.assertEqual(problems, ['the theme picked'])

    def test_it_never_raises_whatever_json_it_is_given(self):
        """The context processor cleans the row on every page, so a value of the wrong type
        anywhere in it must fall back, never raise (a list as the theme once did)."""
        odd = [None, 0, 1.5, True, 'x', [], [1], {}, {'a': 1}]
        shapes = [*odd]
        for v in odd:
            shapes += [{'theme': v}, {'accent': v}, {'own': v}, {'own': {'page': v}}, {'schemes': v},
                       {'schemes': [v]}, {'schemes': [{'id': v, 'palette': v}]},
                       {'schemes': [{'id': 'user-1', 'palette': {'base00': v}}]}, {'theme': 'user-1', 'schemes': [{'id': 'user-1', 'name': v}]}]
        for raw in shapes:
            with self.subTest(raw=raw):
                choice, _problems = themes.normalize(raw)
                themes.css_for(choice)
                themes.catalog(choice)

    def test_a_pasted_scheme_can_be_chosen(self):
        s = {'id': 'user-3', 'name': 'Mine', 'palette': _palette('nord')}
        choice, problems = themes.normalize({'theme': 'user-3', 'schemes': [s]})
        self.assertEqual(problems, [])
        self.assertEqual(choice['theme'], 'user-3')
        self.assertIn('--bg0: #2e3440;', themes.css_for(choice))


class ParseSchemeTests(unittest.TestCase):
    def test_spec_layout(self):
        s = themes.parse_scheme(NORD)
        self.assertEqual(s['name'], 'Nord')
        self.assertEqual(s['palette']['base0D'], '#81a1c1')

    def test_older_flat_layout(self):
        s = themes.parse_scheme(OLD_LAYOUT)
        self.assertEqual(s['name'], 'Old Style')
        self.assertEqual(s['palette']['base00'], '#fafafa')

    def test_missing_colors_are_named(self):
        text = NORD.replace('  base0A: "#EBCB8B"\n', '').replace('  base0F: "#5E81AC"\n', '')
        with self.assertRaises(themes.SchemeError) as cm:
            themes.parse_scheme(text)
        self.assertEqual(str(cm.exception), 'That has 14 of the 16 colors. Missing: base0A, base0F.')

    def test_empty_and_not_yaml(self):
        for text in ('', '   ', '- a\n- b\n', '{{{'):
            with self.subTest(text=text), self.assertRaises(themes.SchemeError):
                themes.parse_scheme(text)


class _AppTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)

    def tearDown(self):
        self.t.cleanup()

    def _store(self, value):
        db.session.merge(UserPref(key=themes.PREF_KEY, value=json.dumps(value) if not isinstance(value, str) else value))
        db.session.commit()

    def _head(self, path='/'):
        html = self.t.client.get(path).get_data(as_text=True)
        return html.split('</head>')[0]


class FirstPaintThemeTests(_AppTests):
    def test_the_theme_style_comes_after_style_css_and_before_any_script(self):
        self._store({'theme': 'nord'})
        head = self._head()
        sheet = head.index('css/style.css')
        theme = head.index('<style id="theme-css">')
        self.assertLess(sheet, theme)
        self.assertLess(theme, head.index('<script'))
        self.assertIn('--bg0: #2e3440;', head)

    def test_nothing_stored_draws_system(self):
        head = self._head()
        self.assertIn('<style id="theme-css">@media (prefers-color-scheme: light)', head)

    def test_a_row_that_is_not_json_draws_system_and_never_500s(self):
        self._store('{not json')
        with self.assertLogs('app.themes', level='WARNING'):
            resp = self.t.client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('@media (prefers-color-scheme: light)', resp.get_data(as_text=True))

    def test_a_hand_edited_row_cannot_put_markup_in_the_page(self):
        self._store({'theme': 'own', 'own': {'page': '</style><script>window.x=1</script>'}})
        with self.assertLogs('app.themes', level='WARNING'):
            head = self._head()
        self.assertNotIn('window.x', head)


class BadRowTests(_AppTests):
    def test_the_generic_prefs_route_cannot_break_every_page(self):
        """/api/user-prefs writes any JSON under any key, the theme's row included."""
        self.t.client.post('/api/user-prefs/theme', json={'value': {'theme': ['x'], 'accent': {'a': 1}}})
        with self.assertLogs('app.themes', level='WARNING'):
            resp = self.t.client.get('/recordings')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.t.client.get('/api/theme').status_code, 200)

    def test_a_bad_row_warns_once_not_on_every_page(self):
        self._store({'theme': 'own', 'own': {'page': 'blue-ish'}})
        with self.assertLogs('app.themes', level='WARNING') as cm:
            self.t.client.get('/')
            self.t.client.get('/recordings')
        self.assertEqual(len(cm.records), 1, cm.output)


class LoginPageThemeTests(unittest.TestCase):
    def test_the_login_page_wears_the_theme(self):
        from werkzeug.security import generate_password_hash
        t = make_test_app(csrf=False, extra_overrides={
            'auth': {'enabled': True, 'password_hash': generate_password_hash('pw'), 'session_timeout_minutes': 0}})
        try:
            db.session.merge(UserPref(key=themes.PREF_KEY, value=json.dumps({'theme': 'solarized-light'})))
            db.session.commit()
            resp = t.app.test_client().get('/login')
        finally:
            t.cleanup()
        self.assertEqual(resp.status_code, 200)
        head = resp.get_data(as_text=True).split('</head>')[0]
        self.assertLess(head.index('css/style.css'), head.index('<style id="theme-css">'))
        self.assertIn('--color-scheme: light;', head)


class ThemeRouteTests(_AppTests):
    def test_get_lists_three_then_the_schemes_then_yours(self):
        body = self.t.client.get('/api/theme').get_json()
        ids = [t['id'] for t in body['themes']]
        self.assertEqual(ids[:3], ['system', 'channelbin-dark', 'channelbin-light'])
        self.assertEqual(ids[-1], 'own')
        kinds = [t['kind'] for t in body['themes'][3:-1]]
        self.assertEqual(kinds, sorted(kinds), 'dark ones first')
        self.assertEqual(body['choice']['theme'], 'system')

    def test_save_then_every_page_opens_in_it(self):
        resp = self.t.client.post('/api/theme', json={'choice': {'theme': 'dracula', 'accent': '#14b8a6'}})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()['choice']['theme'], 'dracula')
        self.assertIn('--accent: #14b8a6;', resp.get_json()['css'])
        self.assertIn('--accent: #14b8a6;', self._head('/recordings'))

    def test_save_refuses_what_cannot_be_read(self):
        resp = self.t.client.post('/api/theme', json={'choice': {'theme': 'nord', 'accent': 'pink'}})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()['error'], 'That theme could not be saved: the accent could not be read.')
        self.assertIsNone(db.session.get(UserPref, themes.PREF_KEY))

    def test_preview_does_not_save(self):
        resp = self.t.client.post('/api/theme/preview', json={'choice': {'theme': 'nord'}})
        self.assertIn('--bg0: #2e3440;', resp.get_json()['css'])
        self.assertIsNone(db.session.get(UserPref, themes.PREF_KEY))

    def test_a_pasted_scheme_is_read_not_saved(self):
        ok = self.t.client.post('/api/theme/scheme', json={'yaml': NORD}).get_json()
        self.assertEqual(ok['scheme']['name'], 'Nord')
        self.assertIsNone(db.session.get(UserPref, themes.PREF_KEY))
        bad = self.t.client.post('/api/theme/scheme', json={'yaml': 'name: x\npalette:\n  base00: "#000000"\n'})
        self.assertEqual(bad.status_code, 400)
        self.assertIn('Missing: base01', bad.get_json()['error'])


if __name__ == '__main__':
    unittest.main()
