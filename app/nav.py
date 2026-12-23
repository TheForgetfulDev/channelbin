"""The app's navigation: the sidebar's groups and links, which pages light each link, and the
top bar's trail (design/standard.md §5, dev/changelog/1964).

One definition. base.html draws the sidebar and the phone's More sheet from GROUPS, and the
trail is worked out from the same links, so a page moved between groups moves everywhere at
once. A link names the endpoint it opens and the endpoints that light it; a page that no link
lights (the login page, an error page) has a trail of its own title only. A page still in beta
says so on its own title (templates/_macros.html::beta_mark), not in the menu.
"""
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from flask import url_for
from markupsafe import Markup

# A link that is drawn only while something is true. Each is read from a context value the
# template already has; every value is named here and in base.html's `nav_link()` macro.
WHEN_SETUP_LEFT = 'setup_left'          # Get started, while a setup step is undone
WHEN_REPLACEMENTS = 'replacements'      # Replacements, while a channel waits for one


@dataclass(frozen=True)
class Link:
    key: str
    label: str
    endpoint: str
    icon: str
    # Other endpoints that light this link, exact, and endpoint prefixes (a blueprint's).
    lights: Tuple[str, ...] = ()
    prefixes: Tuple[str, ...] = ()
    when: Optional[str] = None

    def lit(self, endpoint: str) -> bool:
        return (endpoint == self.endpoint or endpoint in self.lights
                or any(endpoint.startswith(p) for p in self.prefixes))


@dataclass(frozen=True)
class Fold:
    """A link that folds open to the links inside it (Setup, System). It has no page."""
    key: str
    label: str
    icon: str
    links: Tuple[Link, ...] = field(default_factory=tuple)

    def lit(self, endpoint: str) -> bool:
        return any(link.lit(endpoint) for link in self.links)


@dataclass(frozen=True)
class Group:
    key: str
    label: str
    items: Tuple[object, ...]


GET_STARTED = Link('getstarted', 'Get started', 'setup.get_started', 'nav-get-started',
                   when=WHEN_SETUP_LEFT)

HOME = Link('home', 'Home', 'dashboard.dashboard', 'nav-home')

GROUPS = (
    Group('watch', 'Watch', (
        HOME,
        Link('guide', 'TV Guide', 'guide.guide', 'nav-guide'),
        Link('search', 'Search', 'channels.channel_browser', 'nav-channel-search',
             lights=('channels.channel_detail',)),
        Link('recordings', 'Recordings', 'recordings.index', 'recordings',
             lights=('recordings.recording_detail',)),
    )),
    Group('library', 'Library', (
        Link('groups', 'Merged channels', 'channel_groups.groups_page', 'group',
             lights=('channel_groups.group_detail',)),
        Link('collections', 'Channel collections', 'channel_collections.collections_page', 'collection',
             lights=('channel_collections.collection_page',)),
        Link('replacements', 'Replacements', 'replacements.review_page', 'replace',
             when=WHEN_REPLACEMENTS),
        Link('hide', 'Hide channels', 'channel_hide_rules.hide_rules_page', 'nav-hide-rules'),
        Link('tags', 'Tags', 'tags.tags_list', 'nav-tags', prefixes=('tags.',)),
        Link('epg', 'EPG manager', 'epg_manager.epg_manager', 'nav-epg-manager',
             prefixes=('epg_manager.',)),
    )),
    Group('output', 'Output', (
        Link('output', 'IPTV Output', 'iptv_output.page', 'nav-iptv-output',
             prefixes=('iptv_output.',)),
        Link('sports', 'Sports', 'sports.sports_page', 'nav-sports',
             prefixes=('sports.',)),
    )),
    Group('admin', 'Admin', (
        Fold('setup', 'Setup', 'nav-setup', (
            Link('accounts', 'Accounts', 'accounts.accounts_list', 'nav-accounts',
                 lights=('providers.lineup_page', 'providers.lineup_category_page'),
                 prefixes=('accounts.',)),
            Link('rules', 'Auto-record', 'auto_rules.rules_page', 'nav-auto-record',
                 prefixes=('auto_rules.',)),
            Link('recprof', 'Recording profiles', 'profiles.profiles_list', 'nav-rec-profiles',
                 prefixes=('profiles.',)),
            Link('hcprof', 'Health check profiles',
                 'health_check_profiles.health_check_profiles_list', 'nav-hc-profiles',
                 prefixes=('health_check_profiles.',)),
            Link('aimcp', 'AI MCP', 'ai_mcp_page.page', 'nav-ai-mcp',
                 prefixes=('ai_mcp_page.',)),
        )),
        # System folds like Setup and holds what it held before the redesign (dev/changelog/1964). Alerts is also the bell's foot link.
        Fold('system', 'System', 'nav-system', (
            # Every health check in one list (DESIGN-collections.md D15, dev/changelog/2263).
            Link('checks', 'Health checks', 'channels.channels_health_checks', 'health-check',
                 lights=('channels.channels_health_checks_guide', 'channels.health_check_detail')),
            # Notifications is a tab of the Alerts page at its old address (dev/changelog/2135).
            Link('alerts', 'Alerts', 'alerts.alert_center', 'nav-alerts',
                 lights=('settings.notifications_settings',), prefixes=('alerts.',)),
            Link('ready', 'Readiness', 'system.readiness_page', 'nav-readiness'),
            Link('jobs', 'Jobs', 'jobs.jobs_page', 'nav-jobs', prefixes=('jobs.',)),
            Link('logs', 'Logs', 'logs.logs_page', 'nav-logs', prefixes=('logs.',)),
            Link('maint', 'Maintenance', 'system.maintenance', 'nav-maintenance'),
            Link('settings', 'Settings', 'settings.settings', 'nav-settings'),
        )),
    )),
)

# The phone's bottom tab bar (design/standard.md §5.3): the pages a person chose, with More
# among them. TABBAR is what a phone shows until they choose. TAB_PREF is the /api/user-prefs
# key holding the choice as {"tabs": [link keys in order], "more": More's place among them};
# tab_choice() is its only reader, and MORE is More's place in the list of slots it returns.
TAB_PREF = 'phone_tabs'
TAB_LIMIT = 5
MORE = 'more'
TABBAR = ('home', 'guide', 'search', 'sports', 'accounts')

# The name each page goes by on the bar, where six buttons share a phone's width.
SHORT_LABELS = {
    'home': 'Home', 'guide': 'Guide', 'search': 'Search', 'recordings': 'Recordings',
    'groups': 'Merged channels', 'collections': 'Collections', 'hide': 'Hide', 'tags': 'Tags', 'epg': 'EPG',
    'output': 'Output', 'sports': 'Sports',
    'accounts': 'Accounts', 'rules': 'Auto-record', 'recprof': 'Profiles', 'hcprof': 'Checks',
    'aimcp': 'AI MCP', 'checks': 'Health',
    'alerts': 'Alerts', 'ready': 'Readiness', 'jobs': 'Jobs', 'logs': 'Logs', 'maint': 'Upkeep',
    'settings': 'Settings',
}


def all_links() -> List[Link]:
    """Every link, Get started first, in the sidebar's order."""
    out = [GET_STARTED]
    for group in GROUPS:
        for item in group.items:
            out.extend(item.links if isinstance(item, Fold) else (item,))
    return out


def link(key: str) -> Link:
    for candidate in all_links():
        if candidate.key == key:
            return candidate
    raise KeyError(key)


def pickable() -> List[Tuple[str, Link]]:
    """(group name, link) of every page that can be a tab, in the menu's order. A link that
    comes and goes (Get started, Replacements) is not one: its tab would come and go too."""
    out = []
    for group in GROUPS:
        for item in group.items:
            for inner in (item.links if isinstance(item, Fold) else (item,)):
                if inner.when is None:
                    out.append((group.label, inner))
    return out


def tab_choice(stored) -> List[str]:
    """The bar's slots in order, MORE among them, from the saved choice. The prefs route
    stores whatever it is sent, so everything is held to the rules here: a key that names no
    pickable page is skipped, a page is on the bar once, at most TAB_LIMIT of them, and
    nothing usable means the default."""
    if not isinstance(stored, dict):
        stored = {}
    saved = stored.get('tabs')
    allowed = {inner.key for _, inner in pickable()}
    tabs = []
    for key in saved if isinstance(saved, list) else ():
        if isinstance(key, str) and key in allowed and key not in tabs:
            tabs.append(key)
    tabs = tabs[:TAB_LIMIT]
    more = stored.get('more')
    if not tabs:
        tabs, more = list(TABBAR), None
    if not isinstance(more, int) or isinstance(more, bool):
        more = len(tabs)
    tabs.insert(max(0, min(more, len(tabs))), MORE)
    return tabs


def longest_word(name: str) -> int:
    """The length of a label's longest word, which is what its size on the bar has to fit. A
    word ends at a space or a hyphen, the places a line may break."""
    return max(len(word) for word in name.replace('-', ' ').split())


def slot_names(slots) -> str:
    """The bar as one line of words, for Settings."""
    return ', '.join('More' if key == MORE else SHORT_LABELS[key] for key in slots)


def tabbar(slots):
    """The bar to draw for `slots` (tab_choice()'s answer): each a dict with the link (None
    for More), its short name and the longest word of it."""
    out = []
    for key in slots:
        name = 'More' if key == MORE else SHORT_LABELS[key]
        out.append({'link': None if key == MORE else link(key), 'name': name,
                    'word': longest_word(name)})
    return out


def tab_boot(slots, endpoint: str) -> dict:
    """What static/js/phone-tabs.js needs to draw the bar and the editor: `endpoint` is the
    page shown, whose link lights its tab. Built inside a request: each page's address is
    url_for's."""
    place = _place(endpoint)
    return {
        'pref': TAB_PREF,
        'more': MORE,
        'lit': place[2].key if place else '',
        'limit': TAB_LIMIT,
        'slots': list(slots),
        'default': tab_choice(None),
        'pages': [{'key': inner.key, 'label': inner.label, 'short': SHORT_LABELS[inner.key],
                   'icon': inner.icon, 'group': group, 'href': url_for(inner.endpoint)}
                  for group, inner in pickable()],
    }


def _place(endpoint: str):
    """(group, fold or None, link) of the link `endpoint` lights, or None."""
    if GET_STARTED.lit(endpoint):
        return None, None, GET_STARTED
    for group in GROUPS:
        for item in group.items:
            if isinstance(item, Fold):
                for inner in item.links:
                    if inner.lit(endpoint):
                        return group, item, inner
            elif item.lit(endpoint):
                return group, None, item
    return None


def page_title(raw_title: str) -> str:
    """A page's own name from its <title> text ("NBC - ChannelBin" is "NBC"), as plain text:
    the block arrives already escaped, and the template escapes what this returns once more."""
    title = Markup(raw_title or '').striptags()
    for tail in (' - ChannelBin', ' | ChannelBin'):
        if title.endswith(tail):
            title = title[:-len(tail)].strip()
    return title if title and title != 'ChannelBin' else ''


def trail(endpoint: Optional[str], raw_title: str = '') -> List[Tuple[str, Optional[str]]]:
    """[(label, href or None)] for the top bar: the group, the fold, the page's link, and on a
    page that is not the link's own (a group's page, a recording) the page's own title. The
    last entry is where the person is and never a link."""
    title = page_title(raw_title)
    place = _place(endpoint or '')
    if place is None:
        return [(title, None)] if title else []
    group, fold, lit = place
    out = []
    if group is not None:
        out.append((group.label, None))
    if fold is not None:
        out.append((fold.label, None))
    if endpoint == lit.endpoint or not title:
        out.append((lit.label, None))
    else:
        out.append((lit.label, url_for(lit.endpoint)))
        out.append((title, None))
    return out
