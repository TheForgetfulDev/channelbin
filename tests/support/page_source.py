"""A page's source as one text, for the static checks that read a template or script whole.

The group page and a game's check page share their Channels card and live card through
`{% include 'channels/_check_*.html' %}` (dev/changelog/1888), so a check that reads
`templates/channels/group_detail.html` for the + Filter or Columns markup reads the included
files in their place.
"""
import os
import re

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_SHARED_INCLUDE = re.compile(r"\{% include '(channels/_check_[a-z_]+\.html)' %\}")


def read_source(rel):
    """The file's text; in a template, each shared check include is replaced by its file."""
    with open(os.path.join(REPO, rel), encoding='utf-8') as fh:
        text = fh.read()
    if rel.startswith('templates/'):
        text = _SHARED_INCLUDE.sub(lambda m: read_source(f'templates/{m.group(1)}'), text)
    return text
