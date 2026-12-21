"""A band row that changes its columns on a phone names its own grid areas.

The phone's band row (style.css, design/standard.md 4.10) places its parts by three named
areas, "lead main acts" over "lead chips acts". A row kind that sets only two columns there
keeps those three areas: its `.row-acts` lands in an implicit third column beside the words,
or on top of them. Both happened: Readiness' capability rows drew their buttons over their
words (dev/docs/BUGS.md 2026-12-21 @ 11:48:46 AM), and the IPTV output page's play rows
squeezed a channel's name to 40px, one word a line (dev/docs/BUGS.md 2026-12-21, the play
rows on a phone; dev/changelog/2142).

    python3 -m unittest tests.test_band_row_phone_areas
"""
import glob
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _phone_blocks(css):
    """The bodies of every @media block that applies at 960px and under."""
    for m in re.finditer(r'@media[^{]*max-width:\s*960px[^{]*\{', css):
        i = m.end()
        depth = 1
        j = i
        while depth and j < len(css):
            if css[j] == '{':
                depth += 1
            elif css[j] == '}':
                depth -= 1
            j += 1
        yield css[i:j - 1]


def _sources():
    paths = [os.path.join(REPO, 'static', 'css', 'style.css')]
    paths += glob.glob(os.path.join(REPO, 'static', 'css', '*.css'))
    paths += glob.glob(os.path.join(REPO, 'templates', '*.html'))
    for path in sorted(set(paths)):
        with open(path, encoding='utf-8') as fh:
            yield os.path.relpath(path, REPO), re.sub(r'/\*.*?\*/', '', fh.read(), flags=re.S)


def _column_rules():
    """(file, selector, declarations) of each phone rule that sets a band row kind's columns."""
    for rel, css in _sources():
        for body in _phone_blocks(css):
            for r in re.finditer(r'([^{}]*\.band-row\.[\w-]+[^{}]*)\{([^}]*)\}', body):
                sel, decl = r.group(1).strip(), r.group(2)
                if 'grid-template-columns' in decl and '>' not in sel:
                    yield rel, sel, decl


class BandRowPhoneAreasTests(unittest.TestCase):
    def test_the_scan_finds_the_row_kinds_it_guards(self):
        """A scan that finds nothing proves nothing: these kinds set their own columns."""
        found = {sel for _, sel, _ in _column_rules()}
        for kind in ('.band-row.rd-cap', '.band-row.mt-ix', '.band-row.of-play-row'):
            self.assertIn(kind, found)

    def test_a_row_that_sets_its_columns_names_its_areas(self):
        missing = [f'{rel}: {sel}' for rel, sel, decl in _column_rules()
                   if 'grid-template-areas' not in decl]
        self.assertEqual(missing, [], 'a band row sets its phone columns but not its areas, so '
                         'its parts fall into the shared row\'s three areas')


if __name__ == '__main__':
    unittest.main()
