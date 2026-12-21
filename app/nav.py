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
        Link('groups', 'Channel groups', 'channel_groups.groups_page', 'group',
             lights=('channel_groups.group_detail', 'channels.channels_health_checks',
                     'channels.channels_health_checks_guide', 'channels.health_check_detail')),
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

# The phone's bottom tab bar, a fixed set until a person can choose their own
# (design/standard.md §5.3). More is drawn after them by base.html.
TABBAR = (
    ('home', 'Home'),
    ('guide', 'Guide'),
    ('search', 'Search'),
    ('sports', 'Sports'),
    ('accounts', 'Accounts'),
)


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


def tabbar():
    """[(Link, short label)] for the phone's tab bar."""
    return [(link(key), label) for key, label in TABBAR]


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
