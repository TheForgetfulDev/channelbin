"""The navy look's tokens and the rules that keep it one theme (dev/docs/design/standard.md 2,
dev/changelog/1963).

The whole color set is one theme: a later theme replaces it whole, so a value that drifts
from the standard, or a fill that goes back to the retired dark ink, is a page that no
longer changes with the others. And the colors must be on screen at the first paint - the
backlog item this settled asked that no page ever flash the wrong colors while it loads,
which holds as long as every color comes from the stylesheet, and the person's theme the
server writes right after it (dev/changelog/2011), both read before the page draws, and no
script applies one later.

  python3 -m unittest tests.test_design_tokens
"""
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STYLE = os.path.join(REPO, 'static', 'css', 'style.css')

# design/standard.md 2.2 to 2.7's values for the tokens item 4 of the redesign set.
NAVY = {
    '--bg0': '#0a1120', '--bg-side': '#0d1628', '--bg1': '#121c31', '--bg2': '#172340',
    '--bg3': '#1b2a4b', '--border-soft': '#22304f', '--border': '#2c3d63', '--text': '#e8eef9',
    '--text-muted': '#9aa8c3', '--text-faint': '#6f7f9f', '--logo-tile': '#e9eef7',
    '--on-logo-tile': '#23304a',
    '--tooltip-bg': '#050a14', '--bg-over': '#1b2d52', '--over-edge': '#3460ad',
    '--scrim': 'rgba(0,0,0,.65)',
    '--accent': '#3b82f6', '--accent-hover': '#5194ff', '--accent-solid': '#2563eb',
    '--accent-text': '#93c5fd', '--on-solid': '#ffffff',
    '--ok': '#22c55e', '--ok-solid': '#15803d', '--ok-text': '#86efac',
    '--warn': '#f59e0b', '--warn-solid': '#b45309', '--warn-text': '#fcd34d',
    '--bad': '#f05252', '--bad-solid': '#c81e1e', '--bad-text': '#fca5a5',
    '--info': '#60a5fa', '--info-solid': '#1d4ed8', '--info-text': '#93c5fd',
    '--live': '#f05252', '--live-solid': '#c81e1e',
    '--purple': '#a78bfa', '--purple-solid': '#6d28d9', '--purple-text': '#c4b5fd',
    '--neutral': '#9aa8c3', '--neutral-solid': '#34425f',
    '--band-good': '#9fc93c', '--band-fair': '#e2823a',
    '--tile-blue-fg': '#7fb0ff', '--tile-green-fg': '#5fe08f', '--tile-violet-fg': '#c4b2ff',
    '--tile-amber-fg': '#fbbf4d', '--tile-teal-fg': '#5eead4', '--tile-rose-fg': '#f9a8d4',
    '--radius': '14px', '--radius-sm': '9px', '--ctl-h': '38px', '--fs-4xl': '1.85rem',
}


def _read(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


def _root():
    css = re.sub(r'/\*.*?\*/', '', _read(STYLE), flags=re.S)
    body = re.search(r':root\s*\{(.*?)\}', css, re.S).group(1)
    return dict(re.findall(r'(--[\w-]+)\s*:\s*([^;]+);', body))


class NavyTokenTests(unittest.TestCase):
    def test_every_token_has_the_standards_value(self):
        root = _root()
        wrong = {k: (root.get(k), v) for k, v in NAVY.items() if (root.get(k) or '').strip() != v}
        self.assertEqual(wrong, {}, 'token: (style.css, design/standard.md 2)')

    def test_each_status_has_its_four_shades(self):
        root = _root()
        for status in ('ok', 'warn', 'bad', 'info', 'purple'):
            for shade in ('', '-solid', '-soft', '-text'):
                with self.subTest(token=f'--{status}{shade}'):
                    self.assertIn(f'--{status}{shade}', root)


class RetiredInkTests(unittest.TestCase):
    def test_no_stylesheet_template_or_script_uses_the_dark_ink(self):
        """`--accent-contrast` put near-black text on the bright fills; the fills are the deep
        -solid shades now and every one takes `--on-solid` (design/standard.md 2.3)."""
        offenders = []
        for top in ('static', 'templates'):
            for root, _dirs, files in os.walk(os.path.join(REPO, top)):
                for name in files:
                    if name.endswith(('.css', '.html', '.js')):
                        path = os.path.join(root, name)
                        body = re.sub(r'/\*.*?\*/', '', _read(path), flags=re.S)
                        if 'var(--accent-contrast)' in body:
                            offenders.append(os.path.relpath(path, REPO))
        self.assertEqual(offenders, [])

    def test_a_status_badge_is_a_solid_fill(self):
        """A chip is a status word on a solid fill (design/standard.md 4.20): readable on a
        dim phone, which the old tint behind a colored word was not."""
        css = _read(STYLE)
        tones = dict(re.findall(r'^\.(b-[a-z]+) \{ background: var\((--[\w-]+)\); \}', css, re.M))
        self.assertEqual(set(tones), {'b-live', 'b-done', 'b-sched', 'b-fail', 'b-abort', 'b-concat',
                                      'b-paused', 'b-retry', 'b-running', 'b-warn', 'b-auto', 'b-neutral'})
        for cls, token in tones.items():
            with self.subTest(cls=cls):
                self.assertTrue(token.endswith('-solid'), token)
        badge = re.search(r'^\.badge \{(.*?)\}', css, re.M | re.S).group(1)
        self.assertIn('color: var(--on-solid)', badge)
        self.assertNotIn('uppercase', badge)


class FirstPaintTests(unittest.TestCase):
    def test_the_stylesheet_comes_before_any_script(self):
        """The colors are on screen at the first paint: the one stylesheet is read before
        anything runs, and nothing in <head> applies a color later."""
        for name in ('base.html', 'login.html'):
            with self.subTest(template=name):
                head = _read(os.path.join(REPO, 'templates', name)).split('</head>')[0]
                sheet = head.index("filename='css/style.css'")
                script = head.find('<script')
                self.assertTrue(script < 0 or sheet < script, 'style.css must come first')
                self.assertNotRegex(head, r'setProperty\(\s*[\'"]--')
                # The person's theme (app/themes.py, dev/changelog/2011) follows the stylesheet
                # it overrides and comes before anything runs.
                theme = head.index('<style id="theme-css">{{ theme_css }}</style>')
                self.assertLess(sheet, theme)
                self.assertTrue(script < 0 or theme < script, 'the theme must be in place before any script')

    def test_no_script_sets_a_theme_color(self):
        offenders = []
        js = os.path.join(REPO, 'static', 'js')
        for name in os.listdir(js):
            if name.endswith('.js') and re.search(r'documentElement\.style\.setProperty\(\s*[\'"]--(bg|text|accent|ok|warn|bad)',
                                                  _read(os.path.join(js, name))):
                offenders.append(name)
        self.assertEqual(offenders, [])



def _rule(path, selector):
    """The first rule whose selector list is exactly `selector`, comments stripped."""
    css = re.sub(r'/\*.*?\*/', '', _read(path), flags=re.S)
    m = re.search(r'(?:^|\})\s*' + re.escape(selector) + r'\s*\{([^}]*)\}', css, re.S)
    return m.group(1) if m else ''


class OverSurfaceTests(unittest.TestCase):
    """Everything that opens over a page draws itself on --bg-over with an --over-edge, and a
    sheet or a chip's list on a phone has a scrim behind it (dev/changelog/2195): drawn in the
    page's own card color, the Background jobs sheet over the Accounts page and Search's box
    menu and selection bar went unnoticed."""

    SURFACES = (
        ('style.css', '.modal-panel'), ('style.css', '.pop-panel'), ('style.css', '.menu'),
        ('style.css', '.side-panel'), ('channel-search.css', '.sugg'),
        ('channel-search.css', '.sel-float-bar'), ('guide.css', '.guide-pop'),
        ('guide.css', '.saved-search-dropdown'),
    )

    def test_each_surface_is_drawn_on_the_over_color(self):
        for sheet, sel in self.SURFACES:
            with self.subTest(surface=sel):
                body = _rule(os.path.join(REPO, 'static', 'css', sheet), sel)
                self.assertIn('background: var(--bg-over)', body)
                self.assertIn('var(--over-edge)', body)

    def test_inside_each_surface_the_card_shade_is_the_surface(self):
        css = re.sub(r'/\*.*?\*/', '', _read(STYLE), flags=re.S)
        m = re.search(r'([^{}]*)\{\s*--bg1: var\(--bg-over\);', css)
        self.assertTrue(m, 'no rule sets --bg1 to the over color')
        listed = {s.strip() for s in m.group(1).split(',')}
        self.assertEqual(listed, {sel for _, sel in self.SURFACES})

    def test_a_dialog_and_a_chips_list_on_a_phone_have_a_scrim(self):
        self.assertIn('background: var(--scrim)', _rule(STYLE, '.modal-backdrop'))
        css = _read(STYLE)
        self.assertRegex(css, r'\.pop-scrim:not\(\[hidden\]\) \{[^}]*background: var\(--scrim\)')
        self.assertIn('<div class="pop-scrim" hidden></div>', _read(os.path.join(REPO, 'templates', 'base.html')))
        js = _read(os.path.join(REPO, 'static', 'js', 'nav-alerts.js'))
        self.assertIn('scrim.hidden = false', js)
        self.assertIn('scrim.hidden = true', js)


if __name__ == '__main__':
    unittest.main()
