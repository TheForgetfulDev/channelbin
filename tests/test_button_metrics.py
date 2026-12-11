"""A button's label sits in the middle and an icon-only button is as tall as one with words
(dev/docs/BUGS.md 2026-12-11 @ 04:40:00 PM ET).

Inter's ascent and descent round to whole pixels and the browser floors half the leftover line
height, so the fractional line-height the buttons inherited left capitals a pixel above center,
and an icon-only button (no line box of its own) came out 7px shorter than the text button
beside it, the kebab next to Play. The fix is a whole-pixel line-height with an even leftover,
and a min-height on every button. jsdom computes no layout, so this reads the stylesheet.
"""
import os
import re
import unittest

CSS = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'static', 'css', 'style.css')


def _rule(css, selector):
    m = re.search(r'(?:^|\n)' + re.escape(selector) + r'\s*\{([^}]*)\}', css)
    assert m, f'{selector} has no rule'
    return m.group(1)


def _px(body, prop):
    m = re.search(r'(?<![-\w])' + prop + r':\s*(\d+)px', body)
    return int(m.group(1)) if m else None


def _padding_y(body):
    m = re.search(r'padding:\s*(\d+)px\s+\d+px', body)
    return int(m.group(1))


class ButtonMetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(CSS, encoding='utf-8') as f:
            cls.css = f.read()

    def _check(self, selector, font_content_px, height):
        body = _rule(self.css, selector)
        line = _px(body, 'line-height')
        self.assertIsNotNone(line, f'{selector} needs a whole-pixel line-height')
        # Even leftover around the rounded content area, so the browser's floor of half of it
        # loses nothing.
        self.assertEqual(0, (line - font_content_px) % 2, f'{selector} line-height {line}')
        self.assertEqual(height, _px(body, 'min-height'), selector)
        self.assertEqual(height, 2 + 2 * _padding_y(body) + line, selector)

    def test_a_button_is_38px_with_an_even_line(self):
        self._check('.btn', 18, 38)

    def test_a_small_button_is_32px_with_an_even_line(self):
        self._check('.btn-sm', 16, 32)

    def test_an_icon_button_is_as_tall_as_its_neighbors_and_square(self):
        self.assertIsNone(_px(_rule(self.css, '.btn-icon'), 'min-height'),
                          'an icon button takes its height from .btn')
        self.assertEqual(38, _px(_rule(self.css, '.btn-icon'), 'min-width'))
        self.assertEqual(32, _px(_rule(self.css, '.btn-sm.btn-icon'), 'min-width'))
        # .btn-sm.btn-icon only narrows the padding; its 32px comes from .btn-sm.
        self.assertIsNone(_px(_rule(self.css, '.btn-sm.btn-icon'), 'min-height'))


if __name__ == '__main__':
    unittest.main()
