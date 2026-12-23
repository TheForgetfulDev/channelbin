"""A channel group is a "merged channel" to a person, and what is in it is a "channel"
(dev/changelog/2266). The code keeps group and member; no text the app shows, logs or alerts with
does. The text is read off the source by tests/support/shown_text.py, so a comment or an identifier
is never judged."""
import glob
import os
import re
import unittest

from tests.support.shown_text import spans_of

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

WORD = re.compile(r'(?<![\w\-/#.\[=_?&:{])(?:[Cc]hannel[ -][Gg]roups?|[Gg]roups?|[Gg]rouped|[Gg]rouping|[Uu]ngrouped|'
                  r'[Mm]embers?|[Mm]embership)(?![\w\-=\]/(\[])')

# The same words handed to a counting helper, or chosen by one: counted(n, 'group'), and the
# 'groups' : 'group' of a plural written by hand.
COUNTED = re.compile(r"""\b(?:counted|plural|one_or_many)\((?:[^()'"]|\([^()]*\))*['"](?:channel )?(?:group|member)['"]"""
                     r"""|['"](?:groups|members)['"] ?: ?['"](?:group|member)['"]"""
                     r"""|['"](?:group|member)['"] ?: ?['"](?:groups|members)['"]"""
                     r"""|(?<![\w-])(?:group|member)\$\{""")

# The new name put in where "group" was only half of the phrase, on two lines or in two literals.
DOUBLED = re.compile(r"""\b[Cc]hannel\s+(?:['"`]\s*\+?\s*f?['"`]\s*)?merged channel|[Mm]erged channel merged""")

# What an upgrade from an old version stored or said, in the words of that version.
SKIPPED = {'app/migrations.py'}

# (file, a piece of the line): a group that is not a channel group, a stored key, or an error only
# a programmer reads. A new entry says here which of those it is.
ALLOWED = [
    # A key an alert's source or a remembered choice is stored under.
    ('app/channel_groups.py', "f'group:{group"),
    ('static/js/group-detail.js', 'pickMemory(`group:'),
    # Field names, and errors about a state the code cannot reach.
    ('app/channel_collections.py', 'unknown dynamic member state'),
    ('app/channel_collections.py', 'unknown member owner kind'),
    ('app/channel_collections_view.py', 'unknown dynamic member state'),
    ('app/output_arrangement_view.py', 'unknown dynamic member state'),
    ('app/output_arrangement_view.py', 'is not in its channel collection right now'),
    ('app/channel_groups.py', "'member selection'"),
    ('app/channel_groups.py', "'members filtered override reference'"),
    ('app/routes/iptv_output.py', 'IPTV output: member %d of channel collection'),
    # Being in one, not a member of it.
    ('app/routes/replacements.py', 'merged channel membership'),
    ('app/support_bundle.py', 'membership in this bundle'),
    ('static/js/dup-modal.js', 'merged channel membership'),
    # Channels a game's card sorts under a heading; a scan's sets of like schedules; the hide
    # rules' own "Grouped" view of a provider's categories.
    ('app/sports_view.py', 'each group says why'),
    ('static/js/epg-manager-page.js', 'open a group to see its copies'),
    ('static/js/epg-manager-page.js', 'Show every group'),
    ('static/js/epg-manager-page.js', '} groups${where}'),
    ('static/js/epg-manager-page.js', 'No group from the last scan'),
    ('static/js/epg-manager-page.js', 'none of its groups'),
    ('static/js/hide-rules.js', "label: 'Group name'"),
    ('static/js/hide-rules.js', '>Grouped</button>'),
]


def _files():
    for folder, ext in (('app', 'py'), ('templates', 'html'), ('static/js', 'js')):
        for path in sorted(glob.glob(os.path.join(ROOT, folder, '**', f'*.{ext}'), recursive=True)):
            rel = os.path.relpath(path, ROOT)
            if rel not in SKIPPED:
                yield rel, path


def old_words(path, source):
    """(line number, line) of each place the text a person reads says group or member."""
    lines, found = source.split('\n'), []
    for start, end in spans_of(path, source):
        for m in WORD.finditer(source, start, end):
            low = m.group()[0].islower()
            # A whole literal in lower case is a key or a kind ('group'), not wording.
            if low and (source[start:end] == m.group()
                        or (source[m.start() - 1] in '\'"' and source[m.end():m.end() + 1] in ('\'', '"'))):
                continue
            number = source.count('\n', 0, m.start()) + 1
            if (number, lines[number - 1]) not in found:
                found.append((number, lines[number - 1]))
    for number, line in enumerate(lines, 1):
        if COUNTED.search(line) and (number, line) not in found:
            found.append((number, line))
    return found


class MergedChannelWordingTests(unittest.TestCase):

    def test_no_shown_text_says_group_or_member(self):
        bad, used, read = [], set(), 0
        for rel, path in _files():
            with open(path, encoding='utf-8') as fh:
                source = fh.read()
            read += 1
            for number, line in old_words(rel, source):
                hit = [a for a in ALLOWED if a[0] == rel and a[1] in line]
                used.update(hit)
                if not hit:
                    bad.append(f'{rel}:{number}: {line.strip()[:160]}')
        self.assertGreater(read, 200, 'the sweep read almost nothing')
        self.assertEqual(bad, [], 'say merged channel and channel (dev/changelog/2266):\n' + '\n'.join(bad))
        self.assertEqual([a for a in ALLOWED if a not in used], [], 'an exception nothing needs any more')

    def test_the_name_is_not_put_in_twice(self):
        bad = []
        for rel, path in _files():
            with open(path, encoding='utf-8') as fh:
                source = fh.read()
            bad += [f'{rel}:{source.count(chr(10), 0, m.start()) + 1}' for m in DOUBLED.finditer(source)]
        self.assertEqual(bad, [])
        self.assertTrue(DOUBLED.search("into a channel '\n   'merged channel"))

    def test_the_docs_use_the_name(self):
        for rel in ('README.md', 'docs/USER-GUIDE.md', 'docs/QUICK-START.md'):
            with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
                text = fh.read()
            said = re.findall(r'(?i).*\bchannel groups?\b.*', text)
            self.assertEqual([s for s in said if 'Older versions of ChannelBin' not in s], [], rel)

    def test_the_reader_finds_it_where_it_is_shown_and_nowhere_else(self):
        for path, source, lines in (
                ('a.py', '"""A group."""\n# the group\nx = "the group"\ny = \'group\'\nz = f"{x} members"\n', [3, 5]),
                ('a.js', '// a group\nconst a = `the ${b ? "a member" : c} here`;\nconst d = "group";\nif (group) {}\n'
                         "x(counted(gone.size, 'group'));\ny(n === 1 ? 'member' : 'members');\n"
                         "z(`member${n === 1 ? '' : 's'}`);\n", [2, 5, 6, 7]),
                ('a.html', '{# a group #}\n<p>One group</p>\n<style>/* a group */</style>\n<p>{{ "a member" }}</p>\n'
                           '<div role="group">x</div>\n', [2, 4])):
            self.assertEqual([n for n, _line in old_words(path, source)], lines, path)
