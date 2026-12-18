"""A rebuilt page's Customize this page, server half (design/standard.md 4.4).

util.js::initSectionLayout() arranges a page's cards from a layout per device it keeps through
/api/user-prefs (the phone's under the desktop's key plus `_phone`). A page that draws its
first paint already arranged, so no card moves or vanishes as the script takes over, reads
both layouts here and settles them the way the script does. Home (dev/changelog/1992) and an
account's Overview (dev/changelog/2075) share it.
"""
from __future__ import annotations

from typing import Callable

from .sports_view import layout_columns


def settle(pref, sections) -> dict:
    """{order, hidden} for `pref` over `sections`: a card the layout does not name goes in at
    its default place, one that no longer exists is dropped."""
    # duplicated from static/js/util.js::initSectionLayout's settle() - the server draws the
    # first paint the script would otherwise rearrange.
    order = [s for s in (pref or {}).get('order') or [] if s in sections]
    for i, s in enumerate(sections):
        if s not in order:
            order.insert(i, s)
    hidden = [s for s in (pref or {}).get('hidden') or [] if s in sections]
    return {'order': order, 'hidden': hidden}


def page_layout(key: str, sections, cols: dict, names: dict,
                carried: Callable[[], dict | None] | None = None,
                carried_by_device: Callable[[str], dict | None] | None = None) -> dict:
    """Everything Customize this page and the first paint need: each device's stored layout,
    the column each card sits in on a desktop, and each device's order and hidden cards
    settled. `carried` gives the layout a person starts on before they arrange the page (the
    cards they had hidden on the page it replaced), asked once and only when a device has no
    layout of its own; None for none. `carried_by_device` is the same asked once per device
    ('desk', 'phone'), for a page whose old layout was kept per device (a recording's,
    dev/changelog/2093)."""
    from .routes.recordings import read_section_pref
    sections = list(sections)
    prefs = {}
    carried_pref = None
    for device, pref_key in (('desk', key), ('phone', key + '_phone')):
        pref = read_section_pref(pref_key)
        if pref is None and carried_by_device is not None:
            pref = carried_by_device(device) or None
        elif pref is None and carried is not None:
            if carried_pref is None:
                carried_pref = carried() or {}
            pref = carried_pref or None
        prefs[device] = pref
    cols = {k: cols[k] for k in sections}
    return {
        'sections': sections, 'cols': cols,
        'names': {k: names[k] for k in sections},
        'key': key,
        'pref': prefs['desk'], 'pref_phone': prefs['phone'],
        'at': layout_columns(prefs['desk'], cols),
        'desk': settle(prefs['desk'], sections), 'phone': settle(prefs['phone'], sections),
    }
