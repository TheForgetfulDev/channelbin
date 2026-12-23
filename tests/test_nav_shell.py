"""The app shell (design/standard.md §5, dev/changelog/1964): the sidebar's four groups from
app/nav.py, the folds, the folded sidebar, the sticky top bar with its trail and chips, wide
mode, and the phone's top bar, tab bar and More sheet. What the scripts do with all of it is
tests/test_top_bar_js.py and tests/test_menu_revamp_js.py; this file holds the markup, the
model and the stylesheet to their rules.

Each assertion is a thing that broke, or would silently break, if the shell were edited
carelessly:

  * `<body class="nav-min">` is server-rendered, so the first paint has it. The pref has three
    states: never chosen folds the sidebar under 1280 wide by the first script in <body>; a
    choice wins at every width. A corrupt value never 500s a page.
  * Wide mode is a class on <html>, server-rendered from its pref.
  * The sidebar holds exactly app/nav.py's links in its order, under the four group names,
    with Setup and System folding; every page load starts folded except the fold holding the
    page shown (dev/changelog/1372), and a stored fold pref is ignored.
  * The top bar is inside the main column and sticky; the trail names where the person is.
  * The chips exist in both bars, carry no ids, and the phone's has no box numbers.
  * The tab bar has its five links and More until a person chooses (tests/test_phone_tabs.py),
    and the More sheet is a <template>.
  * Retired shell markup, rules and script never come back.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_nav_shell
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import make_test_app  # noqa: E402
from app import db, nav  # noqa: E402
from app.database import UserPref  # noqa: E402

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The sidebar as design/standard.md §5.1 draws it, with System holding what it held before the
# redesign (dev/changelog/1964). Get started heads it while setup is undone.
EXPECTED = [
    ('Watch', ['Home', 'TV Guide', 'Search', 'Recordings']),
    ('Library', ['Merged channels', 'Channel collections', 'Hide channels', 'Tags', 'EPG manager']),
    ('Output', ['IPTV Output', 'Sports']),
    ('Admin', [('Setup', ['Accounts', 'Auto-record', 'Recording profiles', 'Health check profiles', 'AI MCP']),
               ('System', ['Health checks', 'Alerts', 'Readiness', 'Jobs', 'Logs', 'Maintenance', 'Settings'])]),
]


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


def _slice(html, start_marker, end_marker):
    """The substring between two markers, so a check can be scoped to one part."""
    i = html.index(start_marker)
    j = html.index(end_marker, i)
    return html[i:j]


def _sidebar(html):
    return _slice(html, '<aside class="sidebar">', '</aside>')


def _groups(shell):
    """[(group name, [link label or (fold label, [link labels])])] for one rendered copy."""
    out = []
    for m in re.finditer(r'<div class="nav-grp" data-grp="\w+">(.*?)(?=<div class="nav-grp"|</nav>|<div class="more-foot"|$)',
                         shell, re.S):
        body = m.group(1)
        name = re.search(r'<div class="nav-h"><span class="nav-t">([^<]+)</span>', body).group(1)
        items = []
        pos = body.index('</div>') + len('</div>')
        rest = body[pos:]
        for piece in re.finditer(r'<div class="nav-sec[^"]*" data-fold="\w+">.*?<span class="nav-t">([^<]+)</span>.*?'
                                 r'<div class="nav-sec-body">(.*?)</div>\s*</div>'
                                 r'|<a class="nav-link[^"]*" href="[^"]*"[^>]*>.*?<span class="nav-t">([^<]+)</span>',
                                 rest, re.S):
            if piece.group(1):
                items.append((piece.group(1), re.findall(r'<span class="nav-t">([^<]+)</span>', piece.group(2))))
            else:
                items.append(piece.group(3))
        out.append((name, items))
    return out


class _Page(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)

    def tearDown(self):
        self.t.cleanup()

    def get(self, path='/'):
        return self.t.client.get(path).get_data(as_text=True)

    def body_tag(self, path='/'):
        return re.search(r'<body[^>]*>', self.get(path)).group(0)

    def pref(self, key, value):
        db.session.add(UserPref(key=key, value=value))
        db.session.commit()


class NavCollapsedRendersServerSideTests(_Page):
    def test_never_chosen_folds_by_width_at_first_paint(self):
        """No class from the server, a marker, and the first script in <body> folds the
        sidebar between 961 and 1279 wide (design/standard.md §5.1)."""
        html = self.get('/')
        tag = re.search(r'<body[^>]*>', html).group(0)
        self.assertNotIn('nav-min', tag)
        self.assertIn('data-nav-auto', tag)
        after = html[html.index(tag) + len(tag):].lstrip()
        self.assertTrue(after.startswith('<script>if (window.innerWidth > 960 && window.innerWidth < 1280) '
                                         "document.body.classList.add('nav-min');</script>"), after[:200])

    def test_pref_true_renders_nav_min_and_no_width_rule(self):
        self.pref('nav_collapsed', json.dumps(True))
        tag = self.body_tag()
        self.assertIn('class="nav-min"', tag)
        self.assertNotIn('data-nav-auto', tag)

    def test_pref_false_renders_expanded_at_every_width(self):
        self.pref('nav_collapsed', json.dumps(False))
        tag = self.body_tag()
        self.assertNotIn('nav-min', tag)
        self.assertNotIn('data-nav-auto', tag)

    def test_corrupt_pref_is_treated_as_never_chosen(self):
        """A bad value must not 500 the whole app - every page renders this."""
        self.pref('nav_collapsed', '{not json')
        self.assertEqual(self.t.client.get('/').status_code, 200)
        tag = self.body_tag()
        self.assertNotIn('nav-min', tag)
        self.assertIn('data-nav-auto', tag)

    def test_collapse_state_round_trips_through_the_prefs_route(self):
        resp = self.t.client.post('/api/user-prefs/nav_collapsed', json={'value': True})
        self.assertEqual(resp.status_code, 200)
        db.session.expire_all()
        self.assertIn('class="nav-min"', self.body_tag())


class PageForcedNavMinTests(_Page):
    """A page may open with the menu folded whatever the pref says, marking itself so its
    toggle is for that visit only (dev/changelog/1393). Search was that page until its filters
    moved into a side panel (dev/changelog/2003); it now follows the pref like every other."""

    def test_search_follows_the_pref_now(self):
        self.pref('nav_collapsed', json.dumps(False))
        tag = self.body_tag('/channels')
        self.assertNotIn('nav-min', tag)
        self.assertNotIn('data-page-nav-min', tag)

    def test_search_still_folds_when_the_pref_says_so(self):
        self.pref('nav_collapsed', json.dumps(True))
        self.assertIn('class="nav-min"', self.body_tag('/channels'))

    def test_the_toggle_skips_the_save_on_such_a_page(self):
        script = _read('templates/base.html')
        click = script[script.index("btn.addEventListener('click'"):]
        click = click[:click.index('});')]
        self.assertLess(click.index("hasAttribute('data-page-nav-min')"),
                        click.index("/api/user-prefs/nav_collapsed"))


class WideModeTests(_Page):
    def test_off_by_default(self):
        self.assertIn('<html lang="en">', self.get('/'))

    def test_the_pref_puts_the_class_on_html_and_presses_the_switch(self):
        self.pref('wide_mode', json.dumps(True))
        html = self.get('/')
        self.assertIn('<html lang="en" class="wide">', html)
        self.assertRegex(html, r'class="topchip top-wide on" data-wide aria-pressed="true"')


class SidebarTests(_Page):
    def test_the_groups_and_links_are_the_standards(self):
        self.assertEqual(_groups(_sidebar(self.get('/tags'))), EXPECTED)

    def test_get_started_heads_the_menu(self):
        side = _sidebar(self.get('/tags'))
        self.assertEqual(side.index('class="nav-link'), side.index('class="nav-link nav-gs'))
        self.assertLess(side.index('nav-gs'), side.index('data-grp="watch"'))

    def test_replacements_shows_only_while_some_wait(self):
        self.assertNotIn('href="/replacements"', _sidebar(self.get('/tags')))

    def test_every_page_load_starts_folded_except_the_fold_holding_the_page(self):
        def folds(path):
            return dict(re.findall(r'data-fold="(\w+)">\s*<button type="button" class="nav-link nav-fold" '
                                   r'aria-expanded="(\w+)"', _sidebar(self.get(path))))
        self.assertEqual(folds('/'), {'setup': 'false', 'system': 'false'})
        self.assertEqual(folds('/settings'), {'setup': 'false', 'system': 'true'})
        self.assertEqual(folds('/rules'), {'setup': 'true', 'system': 'false'})

    def test_a_stored_fold_pref_changes_nothing(self):
        """An install that ran the remembered folds has a `nav_folds` row. It is ignored."""
        self.pref('nav_folds', json.dumps({'setup': False, 'system': False}))
        self.assertEqual(_sidebar(self.get('/')).count('class="nav-sec is-folded"'), 2)

    def test_the_page_shown_lights_its_link(self):
        for path, href in (('/', '/'), ('/channel-groups', '/channel-groups'), ('/logs', '/logs'),
                           ('/rules', '/rules')):
            lit = re.findall(r'<a class="nav-link active" href="([^"]+)"', _sidebar(self.get(path)))
            self.assertEqual(lit, [href], path)

    def test_the_foot_holds_the_version_and_the_fold_button(self):
        side = _sidebar(self.get('/'))
        foot = side[side.index('<div class="side-foot">'):]
        self.assertIn('class="nav-t side-ver">v', foot)
        self.assertIn('class="btn btn-icon navcollapse"', foot)

    def test_the_retired_links_and_labels_are_gone(self):
        side = _sidebar(self.get('/'))
        for retired in ('>Dashboard<', '>Sports Schedules<', '>Channel Groups<', 'Channels &amp; guide',
                        'nav-hint', 'nav-count-bad', 'nav-count-warn', 'nav-count-live', 'sys-mini'):
            self.assertNotIn(retired, side, retired)


class NavModelTests(_Page):
    def test_every_link_names_a_real_page(self):
        endpoints = {r.endpoint for r in self.t.app.url_map.iter_rules()}
        for link in nav.all_links():
            self.assertIn(link.endpoint, endpoints, link.key)
            for ep in link.lights:
                self.assertIn(ep, endpoints, f'{link.key} lights {ep}')

    def test_every_key_is_unique_and_the_tab_bar_uses_real_ones(self):
        keys = [link.key for link in nav.all_links()]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual([t['link'].key for t in nav.tabbar(nav.tab_choice(None)) if t['link']],
                         ['home', 'guide', 'search', 'sports', 'accounts'])

    def test_no_page_lights_two_links(self):
        for rule in self.t.app.url_map.iter_rules():
            lit = [link.key for link in nav.all_links() if link.lit(rule.endpoint)]
            self.assertLessEqual(len(lit), 1, f'{rule.endpoint} lights {lit}')

    def test_a_title_is_read_as_plain_text(self):
        self.assertEqual(nav.page_title('Tom &amp; Jerry - ChannelBin'), 'Tom & Jerry')
        self.assertEqual(nav.page_title('ChannelBin'), '')


class TopBarTests(_Page):
    def test_the_top_bar_is_inside_the_main_column(self):
        shell = _slice(self.get('/'), '<div class="shell">', '<main class="main')
        self.assertLess(shell.index('<aside class="sidebar">'), shell.index('<div class="colmain">'))
        self.assertLess(shell.index('<div class="colmain">'), shell.index('<header class="topbar">'))

    def test_the_trail_names_where_the_person_is(self):
        def trail(path):
            m = re.search(r'<nav class="trail" aria-label="You are here">(.*?)</nav>', self.get(path), re.S)
            return re.sub(r'<svg.*?</svg>', '|', m.group(1)).replace('\n', '').strip()
        self.assertEqual(trail('/'), '<span>Watch</span>|<b>Home</b>')
        self.assertEqual(trail('/logs'), '<span>Admin</span>|<span>System</span>|<b>Logs</b>')

    def test_a_detail_page_trail_links_its_list_and_ends_in_its_title(self):
        from tests.support import seed
        group = seed.make_group(name='NBC <stations>')
        db.session.commit()
        m = re.search(r'<nav class="trail"[^>]*>(.*?)</nav>', self.get(f'/channel-groups/{group.id}'), re.S)
        self.assertIn('<a href="/channel-groups">Merged channels</a>', m.group(1))
        self.assertNotIn('<stations>', m.group(1))
        # Its name alone: the title's " - Channel Group" is the kind, which the trail already
        # says (the browser check of dev/changelog/1964 found the whole title there).
        self.assertTrue(m.group(1).rstrip().endswith('<b>NBC &lt;stations&gt;</b>'), m.group(1))

    def test_every_page_whose_title_adds_its_kind_names_itself_for_the_trail(self):
        """A title "<name> - <kind> - ChannelBin" puts the kind after the name; such a page
        sets trail_name, or its trail ends in the kind as well."""
        import glob
        for path in glob.glob(os.path.join(_ROOT, 'templates', '**', '*.html'), recursive=True):
            body = open(path, encoding='utf-8').read()
            m = re.search(r'{% block title %}{{ ([\w.]+) }} - .+? - ChannelBin{% endblock %}', body)
            if m:
                self.assertIn('{% block trail_name %}{{ ' + m.group(1) + ' }}{% endblock %}', body,
                              os.path.relpath(path, _ROOT))

    def test_both_bars_carry_the_chips_without_ids_and_only_a_desktop_the_box_numbers(self):
        html = self.get('/')
        desk = _slice(html, '<header class="topbar">', '</header>')
        phone = _slice(html, '<nav class="topnav"', '</nav>')
        pops = lambda bar: re.findall(r'data-pop="(\w+)"', bar)  # noqa: E731
        self.assertEqual(pops(desk), ['stats', 'jobs', 'watch', 'rec', 'bell'])
        self.assertEqual(pops(phone), ['jobs', 'watch', 'rec', 'bell'])
        self.assertIn('data-wide', desk)
        self.assertNotIn('data-wide', phone)
        for bar in (desk, phone):
            self.assertNotIn(' id="', bar)

    def test_the_activity_chips_start_hidden(self):
        """The nothing-active state: the poll shows them."""
        html = self.get('/')
        self.assertEqual(len(re.findall(r'class="topchip chip-(?:job|watch|rec)"[^>]*style="display:none"', html)), 6)

    def test_the_phone_bar_comes_before_the_shell(self):
        html = self.get('/')
        self.assertLess(html.index('<nav class="topnav"'), html.index('<div class="shell">'))
        self.assertLess(html.index('<nav class="tabbar"'), html.index('<div class="shell">'))


class TabBarTests(_Page):
    def _tabs(self, path):
        bar = _slice(self.get(path), '<nav class="tabbar"', '</nav>')
        return re.findall(r'class="tab-btn( tab-more)?( active)?"(?: href="([^"]+)")?', bar)

    def test_five_links_then_more_until_a_person_chooses(self):
        tabs = self._tabs('/tags')
        self.assertEqual([t[2] for t in tabs], ['/', '/guide', '/channels', '/sports', '/accounts', ''])
        self.assertEqual(tabs[-1][0], ' tab-more')

    def test_a_tab_is_lit_on_its_page_and_more_everywhere_else(self):
        self.assertEqual([t[2] for t in self._tabs('/guide') if t[1]], ['/guide'])
        self.assertEqual([t[0] for t in self._tabs('/tags') if t[1]], [' tab-more'])

    def test_more_is_a_template_listing_every_link_flat(self):
        html = self.get('/')
        tpl = _slice(html, '<template id="more-nav">', '</template>')
        self.assertNotIn('nav-fold', tpl)
        flat = [(name, [i if isinstance(i, str) else None for i in items]) for name, items in _groups(tpl)]
        want = [(name, [i for i in items if isinstance(i, str)]
                 + [x for i in items if not isinstance(i, str) for x in i[1]]) for name, items in EXPECTED]
        self.assertEqual([(n, [i for i in items]) for n, items in flat], want)
        self.assertIn('ChannelBin v', tpl)


class ShellSourceTests(unittest.TestCase):
    """Checks that belong to the source rather than to one rendered page."""

    def setUp(self):
        self.css = _read('static/css/style.css')
        self.base = _read('templates/base.html')

    def test_the_top_bar_is_sticky_above_the_page(self):
        rule = _slice(self.css, '\n.topbar {', '}')
        self.assertIn('position: sticky', rule)
        self.assertIn('height: var(--topbar-h)', rule)

    def test_the_folded_sidebar_is_gated_to_a_desktop(self):
        """body.nav-min hides .nav-t, which the More sheet also uses."""
        block = _slice(self.css, '@media (min-width: 961px) {', '\n}')
        for sel in ('body.nav-min .nav-t', 'body.nav-min { --sidebar-w: 72px; }'):
            self.assertIn(sel, block)
        self.assertNotIn('body.nav-min', self.css.replace(block, ''))

    def test_a_page_stops_at_page_max_and_wide_mode_lifts_it(self):
        rule = _slice(self.css, '\n.main {', '}')
        self.assertIn('max-width: var(--page-max)', rule)
        self.assertIn('--page-max: 1680px;', self.css)
        self.assertIn('html.wide { --page-max: none; }', self.css)

    def test_a_phone_bottom_bar_sits_on_the_tab_bar(self):
        """Every fixed bar at the bottom of a phone page offsets by the tab bar's room."""
        for cls in ('page-actbar',):
            self.assertRegex(self.css, r'\.' + cls + r' \{[^}]*position: fixed;[^}]*bottom: var\(--shell-bottom\)')
        self.assertRegex(_read('static/css/channel-search.css'),
                         r'\.sel-float-bar \{ position: fixed;[^}]*bottom: var\(--shell-bottom\)')
        self.assertIn('--shell-bottom: calc(var(--tabbar-h) + env(safe-area-inset-bottom))', self.css)

    def test_folding_draws_nothing_at_runtime(self):
        """The fold button carries both icons and CSS shows one. Drawing the icon in the
        fold script broke every page harness that loads util.js after the page's own
        scripts: under 1280 wide the sidebar folds as the page parses, before icon() exists
        (dev/changelog/1964)."""
        base = _read('templates/base.html')
        setter = _slice(base, 'const setNavMin = (on) => {', '};')
        self.assertNotIn('icon(', setter)
        self.assertIn("{{ icon('menu-collapse', 'ncx ncx-fold') }}{{ icon('menu-expand', 'ncx ncx-open') }}", base)
        self.assertIn('body.nav-min .navcollapse .ncx-open { display: inline-block; }', self.css)

    def test_the_more_grid_shrinks_its_names_to_fit_a_phone(self):
        """A bare 1fr column is at least its longest name, which pushed "Health check
        profiles" past a 375px screen (the browser check of dev/changelog/1964)."""
        self.assertIn('grid-template-columns: repeat(4, minmax(0, 1fr))', _slice(self.css, '.more-grid {', '}'))

    def test_retired_shell_pieces_never_come_back(self):
        for token in ('.setup-flyout', '.activity-dot', '.topnav-menu', '.menu-scrim', '.sys-mini',
                      '.alert-banner', '.app-footer', '.actchip', '.topnav-toggle', '.topnav-sc',
                      '.tt-item', '.tt-more', '.nav-indicators', '.nav-hint'):
            self.assertNotIn(token, self.css, f'{token} rule still present')
        for token in ('topnav-menu', 'topnav-toggle', 'alert-banner', 'sys_mini', 'activity_chips',
                      'dot-tooltip', 'app-footer', 'nav_live_count'):
            self.assertNotIn(token, self.base, f'{token} still in base.html')


class SearchPageNameTests(unittest.TestCase):
    """Channel Search is Search, in the menu and on the page (dev/changelog/1363)."""

    def test_the_page_is_called_search(self):
        t = make_test_app()
        try:
            html = t.client.get('/channels').get_data(as_text=True)
        finally:
            t.cleanup()
        self.assertIn('<title>Search - ChannelBin</title>', html)
        self.assertEqual(re.findall(r'<h1>([^<]*)</h1>', html), ['Search'])
        self.assertNotIn('Channel Search<', html)


class RecordingsHeaderTests(unittest.TestCase):
    """The Recordings header, the same at every width (DESIGN.md §9.3, amended 2026-10-31):
    "Auto-record ->" and "Schedule recording" with a caret. Since the page's rebuild
    (design/standard.md 4.1, dev/changelog/1966) Schedule recording is the one main action and
    Auto-record a plain button beside it."""

    @classmethod
    def setUpClass(cls):
        cls.t = make_test_app()
        cls.html = cls.t.client.get('/recordings').get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.t.cleanup()

    def _head(self):
        return _slice(self.html, '<div class="page-head">', '<div class="empty-state">')

    def test_auto_record_is_a_link_to_the_rules(self):
        self.assertRegex(self._head(), r'<a href="/rules" class="btn">Auto-record '
                                       r'<svg class="icon" data-icon="forward"')

    def test_schedule_recording_is_a_primary_menu_with_a_caret_and_no_plus(self):
        head = self._head()
        self.assertRegex(head, r'<button type="button" class="btn btn-primary" data-menu data-sched-menu'
                               r'[^>]*><svg class="icon" data-icon="record"[^>]*>.*?</svg> '
                               r'Schedule recording <svg class="icon btn-caret" data-icon="dropdown"')
        menu = _slice(head, '<div class="menu">', '</div>')
        self.assertEqual(re.findall(r'<a href="([^"]+)">.*?</svg> ([^<]+)</a>', menu),
                         [('/guide', 'From the TV Guide'),
                          ('/channels?grain=airings', 'From a search'),
                          ('/recordings/new', 'Manual recording')])
        self.assertNotIn('+ Schedule', self.html)


if __name__ == '__main__':
    unittest.main()
