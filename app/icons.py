"""The icon registry: every icon the UI draws, one Material Design Icons (MDI) icon per meaning.

A meaning (`record`, `back`, `more`) names what the icon says, never what it looks like, and
maps to exactly one MDI icon; no two meanings share one, so a picture never means two things
(`tests/test_icon_registry.py`). Templates draw one with the `icon()` Jinja global and scripts
with `util.js::icon()` - the same markup either way - from the generated sprite
`static/icons/mdi-sprite.svg`. Changing a pick is an edit here followed by
`python3 tools/build_icons.py`, which rebuilds the sprite from the pinned `@mdi/js` package.

The picks are the suggested ones from the icon picker in `dev/mockups/45-guide-program-chooser.html`,
which lists the same meanings with their alternatives (`dev/changelog/1319`, `1320`).
"""
from markupsafe import Markup, escape

SPRITE = 'icons/mdi-sprite.svg'

ICONS = {
    # The program-click chooser's actions, and the things it links to.
    'record': 'record',                          # red wherever it appears (style.css)
    'edit-recording': 'calendar-edit',
    'rec-controls': 'tune-vertical',
    'play': 'play',
    'test': 'stethoscope',
    'preview': 'television-play',
    'copy': 'content-copy',
    'airings': 'calendar-search',
    'channel': 'television',
    'group': 'link-variant',
    'collection': 'folder-multiple-outline',     # a channel collection (dev/changelog/2260)
    'recordings': 'filmstrip-box-multiple',

    # Controls.
    'add': 'plus',
    'more': 'dots-horizontal',
    'close': 'close',
    'stop': 'stop',
    'pause': 'pause',
    'resume': 'play-circle-outline',
    'refresh': 'refresh',
    'retrying': 'autorenew',
    'record-again': 'repeat',
    'restart': 'restart-alert',
    'back': 'arrow-left',
    'forward': 'arrow-right',
    'dropdown': 'menu-down',
    'sort-asc': 'arrow-up',
    'sort-desc': 'arrow-down',
    'move-up': 'chevron-up',
    'move-down': 'chevron-down',
    'expand': 'chevron-right',
    'drag': 'drag-vertical',
    'layout': 'tune-variant',
    'search': 'magnify',
    'save-search': 'bookmark-outline',
    'menu': 'menu',
    'more-below': 'chevron-double-down',    # More's list goes on under its foot
    'reveal': 'eye-outline',
    'conceal': 'eye-off-outline',
    'delete': 'delete-outline',
    'health-check': 'heart-pulse',
    'logout': 'logout',
    'menu-collapse': 'chevron-double-left',
    'menu-expand': 'chevron-double-right',
    'theme': 'palette-outline',             # the theme button and its dialog (dev/changelog/2011)
    'stats': 'chart-bar',
    'bottom': 'arrow-collapse-down',
    'to-top': 'arrow-collapse-up',          # Back to the top, on a phone (design/standard.md 5.3)
    'replace': 'swap-horizontal',
    'about': 'information-outline',

    # Status marks.
    'ok': 'check',
    'failed': 'close-circle',
    'warning': 'alert-outline',
    'blocking': 'alert-octagon-outline',
    'key': 'key-variant',
    'finishing': 'progress-check',
    'partial': 'circle-slice-6',
    'best': 'star',
    'health-score': 'gauge',
    'note': 'note-text-outline',
    'locked': 'lock-outline',
    'duplicate': 'card-multiple-outline',
    'also-listed': 'tag-text-outline',            # a name another account gives the same channel
    'time': 'clock-outline',
    'active': 'circle',
    'inactive': 'circle-outline',
    'unknown': 'help-circle-outline',
    'not-set-up': 'minus-circle-outline',

    # The sidebar's destinations. Recordings and Channel Groups use `recordings` and `group`.
    'nav-dashboard': 'view-dashboard-outline',
    'nav-auto-record': 'calendar-sync',
    'nav-guide': 'television-guide',
    'nav-channel-search': 'text-search',
    'nav-epg-manager': 'calendar-multiple-check',
    'nav-sports': 'scoreboard-outline',
    'nav-iptv-output': 'cast',
    'nav-ai-mcp': 'robot-outline',
    'nav-get-started': 'rocket-launch-outline',
    'nav-accounts': 'account-key-outline',
    'nav-rec-profiles': 'movie-cog-outline',
    'nav-hc-profiles': 'clipboard-pulse-outline',
    'nav-tags': 'tag-multiple-outline',
    'nav-hide-rules': 'filter-remove-outline',
    'nav-jobs': 'timer-cog-outline',
    'nav-alerts': 'bell-outline',
    'nav-logs': 'text-box-outline',
    'nav-readiness': 'clipboard-check-outline',
    'nav-maintenance': 'wrench-outline',
    'nav-settings': 'cog-outline',

    # The redesign's new meanings (dev/docs/design/standard.md 7, dev/changelog/1963): the
    # shell's three new destinations, a league's sport when it has no badge, and the parts
    # the rebuilt pages draw.
    'nav-home': 'home-outline',
    'nav-setup': 'toolbox-outline',
    'nav-system': 'server-outline',
    'sport-american-football': 'football',
    'sport-ice-hockey': 'hockey-puck',
    'sport-basketball': 'basketball',
    'sport-motorsport': 'flag-checkered',
    'sport-other': 'trophy-outline',
    'move-across': 'swap-horizontal-variant',
    'wide-mode': 'arrow-expand-horizontal',
    'pip': 'picture-in-picture-bottom-right',
    'swap-pictures': 'swap-vertical-variant',
    'category': 'folder-outline',

    # The System page's numbers and Maintenance's card headings.
    'cpu': 'chip',
    'memory': 'memory',
    'disk': 'harddisk',
    'version': 'tag-outline',
    'tools': 'tools',
    'backup': 'backup-restore',
    'support-bundle': 'zip-box-outline',

    # Settings' Debug section (mockup 106).
    'debug': 'bug-outline',

    # Home's Timeline card heading (mockup 92).
    'timeline': 'chart-timeline-variant',

    # A recording's page (mockup 102): Download beside Play, the Picture card's heading and the
    # Segments card's.
    'download': 'download',
    'picture': 'image-outline',
    'segments': 'view-sequential-outline',

    # Search (mockup 95, dev/changelog/2003): the Filters button that opens the side panel,
    # and the two badges a channel row draws as small marks that had no icon of their own.
    'filter': 'filter-variant',
    'new-channel': 'new-box',
    'missing': 'close-octagon-outline',
    # A channel the stop-using dialog keeps off games, tried last or hid (dev/changelog/2021).
    'kept-off': 'cancel',
    # What a provider's lineups say of a channel on a list (dev/changelog/2047).
    'not-in-lineup': 'playlist-minus',
    # A lineup itself: its card, its page and an empty state (dev/changelog/2051).
    'lineup': 'playlist-star',
    'not-carried': 'access-point-off',
    # A login on the Accounts pages (mockup 100, dev/changelog/2073).
    'login': 'account-key',
    # A host a stream goes out on, an account's Hosts card (mockup 100, dev/changelog/2075).
    'host': 'server-network',
    # A channel whose provider keeps an archive of past programs (dev/changelog/2121).
    'catch-up': 'history',
}


def icon_markup(name, cls, sprite_url):
    """The one spelling of an icon's markup; `util.js::icon()` writes the same string.

    An unknown name raises rather than drawing nothing, so a typo is a failed render the
    test suite sees, not a silently missing icon.
    """
    if name not in ICONS:
        raise KeyError(f'no icon named {name!r} in app/icons.py')
    classes = f'icon {cls}' if cls else 'icon'
    return Markup(f'<svg class="{escape(classes)}" data-icon="{name}" aria-hidden="true">'
                  f'<use href="{escape(sprite_url)}#i-{name}"></use></svg>')


def make_jinja_icon(url_for):
    """The `icon(name, cls='')` Jinja global, bound to the app's own static URL."""
    def icon(name, cls=''):
        return icon_markup(name, cls, url_for('static', filename=SPRITE))
    return icon
