"""Tier 0 - style.css rules of the redesign's shared parts that jsdom cannot see.

jsdom computes no layout, so a part that draws wrong because one rule outweighs another is
invisible to every rendering test. These read the stylesheet and settle the cascade by
specificity and order, the way a browser would, for the rules that apply at every width
(rules inside an @media block are kept apart: they apply only at their widths).

  python3 -m unittest tests.test_shared_parts_css
"""
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# duplicated from tests/test_static_invariants.py (CssBreakpointOverrideTests._rules) - a test
# module importing another test module is the coupling tests/support/ exists to avoid, and this
# copy also splits a rule's selector list and its declarations.
def _rules():
    """[(selector, {prop: value}, in_media, order)] for every style rule of style.css."""
    with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as f:
        css = re.sub(r'/\*.*?\*/', '', f.read(), flags=re.S)
    out, buf, stack, order = [], [], [], 0
    i, n = 0, len(css)
    while i < n:
        c = css[i]
        if c == '{':
            prelude = ''.join(buf).strip()
            buf = []
            if prelude.startswith('@'):
                stack.append(prelude)
                i += 1
                continue
            depth, j = 1, i + 1
            while j < n and depth:
                if css[j] == '{':
                    depth += 1
                elif css[j] == '}':
                    depth -= 1
                j += 1
            props = dict((k.strip(), v.strip()) for k, v in
                         (d.split(':', 1) for d in css[i + 1:j - 1].split(';') if ':' in d))
            in_media = any(s.startswith('@media') for s in stack)
            for sel in prelude.split(','):
                out.append((' '.join(sel.split()), props, in_media, order))
            order += 1
            i = j
            continue
        if c == '}':
            if stack:
                stack.pop()
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    return out


def _specificity(sel):
    ids = len(re.findall(r'#[\w-]+', sel))
    classes = len(re.findall(r'\.[\w-]+|\[[^\]]*\]|:(?!:)[\w-]+', sel))
    types = len(re.findall(r'(?:^|[\s>+~])([a-z][\w-]*)', sel))
    return (ids, classes, types)


def _winner(rules, selectors, prop):
    """The rule among `selectors` that decides `prop` at every width, or None."""
    found = [r for r in rules if r[0] in selectors and prop in r[1] and not r[2]]
    return max(found, key=lambda r: (_specificity(r[0]), r[3])) if found else None


class EmptyStateIconTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-17: an empty state's icon sat 8px high in its tile.

    The empty state (design/standard.md 4.27) is `<div class="empty-state">` holding an icon
    tile, a `<span>` itself, then its words. `.empty-state > span { display: block }` is there
    for the words, but it also outweighed `.icon-tile`'s `inline-grid`, so the tile became a
    block and its icon sat on a text line at the tile's top, on Sports, a provider's lineups and
    every other empty state with a tile."""

    def test_the_tile_rule_outweighs_the_words_rule_and_stays_a_grid(self):
        rules = _rules()
        self.assertIsNotNone(_winner(rules, ('.empty-state > span',), 'display'),
                             'the words rule this guards against is gone; drop this test')
        sel, props, _, _ = _winner(rules, ('.empty-state > span', '.empty-state > .icon-tile',
                                           '.empty-state .icon-tile', '.icon-tile'), 'display')
        self.assertIn(props['display'], ('grid', 'inline-grid'),
                      f'{sel} decides an empty state tile\'s display, and it is {props["display"]}, '
                      'so the icon is not centered in its tile')


class ChipWordSpacingTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-17: a filter chip on a list bar read "AccountisHome".

    `filter-bar.js` writes a chip's words as text with a span between them ("Account
    <span>is</span> X"), and a chip on a list bar is a flex box (`.toolbar .chip`). A flex box
    makes each run of text its own item and drops the spaces at its ends, so the words ran
    together on every page with + Filter. While list-bar chips are flex boxes, the filter chip
    must space its items itself."""

    def test_a_filter_chip_spaces_its_words_when_the_bar_makes_it_a_flex_box(self):
        rules = _rules()
        bar = _winner(rules, ('.toolbar .chip', '.chip'), 'display')
        if bar is None or bar[1]['display'] not in ('flex', 'inline-flex'):
            self.skipTest('list-bar chips are not flex boxes, so their spaces survive')
        gap = _winner(rules, ('.chip.active-filter', '.toolbar .chip.active-filter'), 'gap')
        self.assertTrue(gap and gap[1]['gap'] not in ('0', '0px'),
                        '.chip.active-filter needs a gap: on a list bar it is a flex box, which '
                        'drops the spaces between "Account", "is" and the value')


if __name__ == '__main__':
    unittest.main()
