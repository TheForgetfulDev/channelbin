"""Support bundle export (DESIGN-secrets.md §7): a sanitized zip assembled at request
time for remote troubleshooting - never a copy of dvr.db or raw config.yaml.

Every file written into the zip passes through redact_urls_in_text() before it reaches
the zip - any <scheme>:// token anywhere, in any field, in any table, keeps its scheme
and loses everything after it. This is deliberately blunter than the masking used
elsewhere in the app (mask_creds/mask_url_path, which preserve the host for
on-screen/log diagnostics that never leave this machine) - a bundle is something that
might leave the machine, and even a bare domain is considered private in the IPTV
context this app serves, so nothing here judges which URLs matter. This also means no
per-field masking call is needed for known URL columns (Account.m3u_url/epg_url/
base_url, Channel.stream_url, Recording.url) - the sweep catches all of them, plus
anything in a free-text column nobody thought to check.

Structured files are redacted per value and then serialized (_write_json); free-form
text is redacted whole (_write_text). Those two are the only ways into the zip, so the
choke point is preserved, but the JSON half must not be collapsed back into a single
pass over the serialized blob: in serialized JSON a newline is the two characters '\\'
and 'n' rather than whitespace, so the URL pattern's [^\\s...]+ runs straight through
the line break and eats the start of the following line (dev/changelog/837).

The same reasoning reaches the free-text *names* the user chose, not just URLs
(dev/changelog/840): an account name is routinely the provider's own brand, so shipping
it verbatim hands over exactly the identity the URL redaction above exists to remove.
By default account and channel names are replaced with stable pseudonyms - and account
names are additionally swept out of every other string in the bundle, because ~20 alert
types title themselves f'{account.name}: ...'. A user who does not consider that
identity sensitive can opt in to real names (include_names=True); meta.json always
states which mode produced the bundle and what the residual limits are. The OS username
in a home-directory path is swept in both modes (dev/changelog/1397), and so are the IPTV
output's login usernames and every internet (non-private) address (dev/changelog/1770): a
friend's login and home address never help a diagnosis, and a bundle may be posted publicly.
So are every provider username, every host a provider is known by when it appears without a
scheme, and the values under a failed SQL statement; and in the names-hidden mode the names
of providers, lineups, guide sources and accounts that became lineups (dev/changelog/2061).

How much a table ships is decided by what its size tracks (dev/changelog/841). A table
that grows with the user's own activity ships whole - every row of it is something that
happened on this install, and a report is about one of those. A table that grows with
the provider's catalog does not: its size is set by whichever subscription the user
bought, so it ships as counts over the facets that survive redaction, plus full rows for
the channels something else in the bundle actually points at. channels is the only table
on that side today at 137k rows and 98.5% of a bundle; epg_entries would be the second.
An activity table with a single writer that can fire per catalog row is the third case
(dev/changelog/842): it ships newest-first up to a cap, with its true total stated, so
the ordinary bundle is unchanged and the pathological one stays mailable.

The bundle also answers questions about state that is not in the database at all
(dev/changelog/842): whether the files it names are still on disk, and what the host
had left when it died. Both are best-effort by construction - a stat on a dead network
mount and a /proc read on a non-Linux host must degrade to a stated gap, never to a
failed export.
"""
import ipaddress
import json
import logging
import os
import platform
import re
import sys
import time
import zipfile
from collections import Counter
from datetime import datetime
from io import BytesIO
from urllib.parse import urlsplit

from . import db
from .config import mask_config
from .fmt_utils import iso_or_none
from .database import (
    Account, Channel, ChannelEvent, ChannelGroup, ChannelGroupEvent,
    ChannelGroupMember, JobRun, Recording, RecordingEvent,
    RecordingSegment, AccountSyncLog, Alert, ChannelTest, SECRET_ACCOUNT_FIELDS,
    GROUP_FAILOVER, GROUP_MEMBER_SELECTED,
)
from .tz_utils import parse_epoch_utc
from .url_utils import redact_urls_in_text
from .version import __version__

log = logging.getLogger(__name__)

# The explicit opt-in: SECRET_ACCOUNT_FIELDS members known to be URL-shaped, so the
# write-time redact_urls_in_text() choke point catches them and the flat mask below can
# skip them. Everything else in SECRET_ACCOUNT_FIELDS is masked by default - a fail-open
# default here would ship a future non-URL secret (an API key, a token) into the bundle
# in cleartext, since redact_urls_in_text() only matches <scheme>:// tokens.
_ACCOUNT_URL_SECRET_FIELDS = {'base_url', 'm3u_url', 'epg_url'}

# dvr.log tail cap - the write-time redaction pass catches every URL in the tail
# regardless of when the line was logged; capped so an old line can't dominate the
# bundle (see DESIGN-secrets.md §7's log.dvr.log note). Counts *application* records
# kept after noise filtering (dev/changelog/838), not raw lines - see _LOG_SCAN_LINES.
_LOG_TAIL_LINES = 2000

# How many raw lines to scan from the end of dvr.log to fill _LOG_TAIL_LINES worth of
# application records. Most of a raw window is werkzeug/APScheduler noise - an audited
# bundle's ratio was roughly 22 raw lines per application line - so recovering
# _LOG_TAIL_LINES application lines means reading much further back than that count
# itself. This is a heuristic with headroom over that measured ratio, not a guarantee;
# raise it if a bundle still comes up short. _tail_lines() seeks from EOF regardless of
# total file size, so this stays bounded even with log rotation disabled.
_LOG_SCAN_LINES = 80000

# apscheduler.executors.default messages for a routine job start/finish - high-volume,
# no diagnostic value on their own. A job that actually raised logs a different
# message/level from this source and is untouched by the check below.
_APSCHEDULER_ROUTINE_PREFIX = 'Running job '
_APSCHEDULER_ROUTINE_SUFFIX = 'executed successfully'

# Channel columns worth shipping - an allowlist, not the full row: raw_stream_url is the
# same credential-bearing URL as stream_url pre-normalization (dropped entirely, not just
# masked) and logo_url is a third-party CDN link with no diagnostic value.
#
# The health block is here because a channel's score is routinely the collateral damage
# in the incident being reported, and without it the score can only be reconstructed from
# channel_tests.lifetime_score_after. manual_health_adjustment rides along with the four
# measured columns because it is not optional context: every band the UI shows is the
# *effective* score (health_score + manual_health_adjustment), so health_score alone reads
# wrong on any channel the user has nudged by hand.
_CHANNEL_FIELDS = (
    'id', 'account_id', 'name', 'category_name', 'category_id', 'epg_channel_id',
    'in_guide', 'test_enabled', 'is_duplicate_stream', 'stream_url',
    'health_score', 'health_score_sample_count', 'health_score_updated_at',
    'manual_health_adjustment', 'consecutive_test_failures',
)

# Account columns worth shipping - everything except the secret fields (handled specially
# below) and the relationship-only columns.
_ACCOUNT_FIELDS = (
    'id', 'name', 'account_type', 'status', 'last_sync_at', 'next_sync_at', 'last_error',
    'channel_count', 'hidden_channel_count', 'epg_entry_count', 'color', 'url_normalization',
    'sync_interval_hours', 'sync_enabled', 'max_connections', 'created_at', 'updated_at',
)

# Which tables ship every row, and which ship an aggregate plus the rows a reader could
# actually follow a thread to. The split is by what the table's size tracks
# (dev/changelog/841): a table that grows with the user's own activity - recordings,
# segments, events, tests, alerts, groups - stays whole, because every row of it is a
# thing that happened on this install. A table that grows with the provider's catalog
# does not, because its size is set by whoever the user bought a subscription from and
# has nothing to do with the report being filed. channels is the only such table today;
# epg_entries would be the second.
#
# The scheme+extension pair below is the whole of what channels.stream_url can still say
# once the write-time redaction has removed its host and path: the shape, not the value.
# The extension is matched against this allowlist rather than read as "whatever follows
# the last dot", because a stream URL with no path at all yields the last piece of its
# HOSTNAME under a naive parse ('co', 'com' both occur on a real 137k-row install) -
# which is exactly the provider identity every other rule in this file exists to strip.
_URL_EXTENSIONS = frozenset({'m3u8', 'ts', 'mp4', 'mp3', 'aac', 'm3u', 'asx'})

_URL_SCHEME_RE = re.compile(r'([a-zA-Z][a-zA-Z0-9+.\-]*)://')

# Where a channel id can appear in the rest of the bundle. A channel named by one of
# these has a row shipped in full; every other channel is a line in the aggregate only.
# Add to this list when a table that names channels is added to the bundle - the point of
# the registry is that adding a table and forgetting its channels is one edit, not two
# files apart.
#
# Alert is deliberately absent: it has no channel_id column at all, and reaches channels
# only through recording_id, which Recording already covers.
#
# ChannelEvent is absent for a different reason: it is the one shipped table that is
# capped, so its ids are collected from the rows actually written into the bundle rather
# than from a whole-table DISTINCT (see _channel_event_rows). Asking the table instead
# would pull a full channel row for every channel a mass URL drift touched - which is the
# 137k-row channels.json dev/changelog/841 removed, arriving by a second route.
_CHANNEL_ID_SOURCES = (
    (Recording, Recording.channel_id),
    (RecordingSegment, RecordingSegment.channel_id),
    (ChannelTest, ChannelTest.channel_id),
    (ChannelGroupMember, ChannelGroupMember.channel_id),
    (ChannelGroupEvent, ChannelGroupEvent.channel_id),
)

# Newest-first cap on channel_events. Every other writer of that table is a user action
# (a group change, a hide override, a guide move) and is bounded by what a human did, but
# accounts.py::_write_channel_url_drift_events writes one row per drifted channel and its
# own docstring notes that a mass domain move drifts thousands in a single sync. 117 rows
# on the install this was measured against, so the cap is invisible in normal use and
# exists only for that one case; channel_events.json states the true total either way.
_CHANNEL_EVENT_LIMIT = 5000

# Path columns the bundle already ships, per model - the input to the stat pass. A path
# is only half an answer without it: "the segment is at /dvr/x.ts" and "that file is 4 GB
# / is gone" are different reports, and telling them apart used to take an email round
# trip. Add a model here when a shipped table grows a path column.
_PATH_FIELDS = {
    Recording: ('output_path',),
    RecordingSegment: ('file_path',),
    ChannelTest: ('screenshot_path',),
}

# extra_data keys on the two RecordingEvent types that name a channel by id rather than
# through a foreign key. Without these, a group-driven recording's bundle names the
# member that served it and the member it failed over from as bare integers with no row
# behind them - which was the single hardest part of the audited incident to follow.
_EVENT_CHANNEL_KEYS = ('channel_id', 'from_channel_id', 'to_channel_id')

# Stated in the file itself, not only here: a reader who opens channels.json and finds
# 40 rows must not conclude the install has 40 channels (product principle 1 - a filtered
# artifact never presents itself as the whole truth).
_CHANNELS_NOTE = (
    'This is NOT every channel on the install. Full rows are shipped only for the '
    'channels something else in this bundle refers to; every channel is counted in '
    '"aggregate", whose counts cover the whole table including the rows listed here. '
    'The catalog is routinely six figures of rows whose only redaction-surviving '
    'difference is the shape recorded in the aggregate, so shipping all of it made the '
    'bundle too large to send while answering nothing (dev/changelog/841).')

_CHANNELS_INCLUSION_RULE = (
    'Referenced by a recording, a recording segment, a channel test or a merged channel\'s '
    'membership in this bundle, or named by id in a GROUP_MEMBER_SELECTED / '
    'GROUP_FAILOVER recording event.')

_FULL_ROW_TABLES = (
    (Recording, 'recordings.json'),
    (RecordingEvent, 'recording_events.json'),
    (RecordingSegment, 'recording_segments.json'),
    (AccountSyncLog, 'account_sync_logs.json'),
    (Alert, 'alerts.json'),
    (ChannelTest, 'channel_tests.json'),
    (ChannelGroupMember, 'channel_group_members.json'),
    (ChannelGroupEvent, 'channel_group_events.json'),
    (JobRun, 'job_runs.json'),
)

_APSCHEDULER_NOTE = (
    'The scheduler\'s persisted job store, id and next run time only. Its third column, '
    'job_state, is a pickle of the job\'s callable and arguments - unreadable here and '
    'able to carry values nothing in this file could sanitize - so it is never shipped. '
    'A recording that never started is usually a missing or misdated row in this table.')

_CHANNEL_EVENTS_NOTE = (
    f'The newest {_CHANNEL_EVENT_LIMIT} channel events at most, oldest-first within that '
    'window. "total_event_count" is the whole table; when it exceeds '
    '"included_event_count", older events exist that are not in this file.')


def _json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return value


# The user's name in a home-directory path: `/home/<name>` on Linux, `/Users/<name>` on
# macOS. An install under a home directory carries it into config.yaml's paths, dvr.log and
# every traceback, and it is as much the user's identity as an account name is
# (DESIGN-secrets.md §7, dev/changelog/1397). Only the one path segment goes, so the path
# still says where a file lives. Unanchored on purpose: a home under /srv/home is a home
# too, and sweeping a folder that merely happens to be called `home` costs one path segment.
# A container's /config, /dvr and /app have no home segment, so the sweep finds nothing
# there. `<` cannot start a name, so the pseudonym is never matched again.
HOME_USER_PSEUDONYM = '<user>'
_HOME_DIR_RE = re.compile(r'(/home|/Users)/(?!' + re.escape(HOME_USER_PSEUDONYM)
                          + r')([^/\s\'"<>()\[\]:,;]+)')


# Candidates only: each is parsed by ipaddress before anything is masked, so a timestamp
# (21:56:54) or a version (Chrome/120.0.0.0, kept by the '/' guard) passes untouched.
_IPV4_RE = re.compile(r'(?<![\w./-])(?:\d{1,3}\.){3}\d{1,3}(?![\w-]|\.\d)')
_IPV6_RE = re.compile(r'(?<![\w:.])(?=[0-9A-Fa-f:.]*:[0-9A-Fa-f]*:)[0-9A-Fa-f:.]{2,}(?![\w:])')


# Where a log line names an IPTV output login: after ' on login ' (every Viewer line,
# output_feed._on_login) and in the IPTV Output page's own lines about a login. Matched in
# context so a name too short or too plain to sweep everywhere is still swept here, and read
# from the log tail itself so a login deleted before the play log kept its name is found too.
_LOGIN_IN_LINE_RES = (
    re.compile(r'(\bon login )(\S+?)([:,.)]?)(?=[\s"\']|$)'),
    re.compile(r'(IPTV output: login )(\S+?)( (?:added|deleted|now gets |now plays from |has an? |'
               r'moved from |was already |in config\.yaml ))'),
)


def _login_pseudonyms(cfg, log_text=''):
    """(username, pseudonym) for every IPTV output login a bundle may name: each login by its
    id, and a former login's name that output_feed_plays or a line of `log_text` still carries,
    since its old lines are still in the log. The owner's own login is a row like any other
    since dev/changelog/1781, so it is a <login N> too; a username still in config.yaml's old
    place (a backup restored since the last start, which moves it) is a former login."""
    from .database import OutputFeedLogin, OutputFeedPlay
    pairs = []
    known = set()
    feed = (cfg.get('integrations') or {}).get('output_feed') or {}
    left = '' if feed.get('username') is None else str(feed.get('username')).strip()
    for row in OutputFeedLogin.query.order_by(OutputFeedLogin.id).all():
        pairs.append((row.username, f'<login {row.id}>'))
        known.add(row.username)
    former = {name for (name,) in db.session.query(OutputFeedPlay.feed_login)
              .filter(OutputFeedPlay.feed_login.isnot(None)).distinct()}
    if left:
        former.add(left)
    for pattern in _LOGIN_IN_LINE_RES:
        # A bare number after 'on login' is an id in another module's line, never a name read
        # back from a line ChannelBin wrote about a login.
        former |= {m.group(2) for m in pattern.finditer(log_text or '')
                   if not m.group(2).isdecimal()}
    pairs.extend((name, f'<former login {n}>')
                 for n, name in enumerate(sorted(former - known), start=1))
    return pairs


# A provider username a line ChannelBin wrote still names after the database stopped holding
# it: the playlist's previous login in account_links.playlist_change_line()'s wording. Read so
# the old username is swept like a current one (dev/changelog/2061).
_FORMER_PROVIDER_LOGIN_RES = (
    re.compile(r"login changed from (\S+?) to (\S+?)\.(?:\s|$)"),
    re.compile(r"The playlist's login (\S+) has a new password"),
)

# Where a line names a host without a scheme: a requests error's `host='...'`, the wording
# of account_links' own lines about an account's or a login's hosts, and a guide source named
# after its host, which outlives the source in its alerts. Each is a fixed shape of a line
# ChannelBin writes, so a word that merely follows "host" ("hosts e.g.") is never one.
_HOST_TOKEN = r"((?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*)"
_HOST_IN_LINE_RES = (
    re.compile(r"host='([^'\s]+)'"),
    re.compile(r"\bhost changed from " + _HOST_TOKEN),
    re.compile(r"\bhost changed from \S+ to " + _HOST_TOKEN),
    re.compile(r"\bhost " + _HOST_TOKEN + r"(?::\d+)? (?:added|removed|made active|turned)"),
    re.compile(_HOST_TOKEN + r"(?::\d+)? stopped resolving"),
    re.compile(r"\bnow using " + _HOST_TOKEN),
    re.compile(r'EPG source "' + _HOST_TOKEN + '"'),
)

# The values of a failed SQL statement, as SQLAlchemy prints them under its error. A row's
# values are where a password, a username or a token sits when the statement wrote one, and
# nothing else in the bundle can tell which value is which (dev/changelog/2061).
# Everything to the end of the line goes, closing bracket or not: an error stored cut short
# ends inside the list, and a value may hold a bracket. In serialized JSON the line is one
# string, which ends at its closing quote or an escaped newline.
SQL_PARAMETERS_WITHHELD = '[parameters: withheld from the support bundle]'
_SQL_PARAMETERS_RE = re.compile(r'\[parameters: (?!withheld from the support bundle\])'
                                r'[^\r\n]*')
_SQL_PARAMETERS_SERIALIZED_RE = re.compile(
    r'\[parameters: (?!withheld from the support bundle\])(?:[^"\\\r\n]|\\(?!n).)*')

# What one call of _Sanitizer.text() put in, held out of the text until its last step so no
# later sweep matches inside a pseudonym ('<host 1>' holding a username 'host'): a private-use
# character pair around an index written in private-use characters, none of them a word
# character, so a name next to one still has its boundary.
_HOLD_OPEN, _HOLD_CLOSE, _HOLD_BASE, _HOLD_RADIX = '\ue000', '\ue001', 0xE100, 0x700
_HELD_RE = re.compile('\ue000([\ue100-\ue7ff]+)\ue001')

# A name that is a JSON word or a number, or under three characters, would rewrite ordinary
# text and numbers, so it is never swept by the whole-word name sweep.
_PLAIN_WORDS = frozenset({'null', 'true', 'false'})


def usernames_named_in(text) -> set:
    """The provider usernames a line about a playlist's login names in `text`, the reader
    dev/tools/devbox.py shares to scrub prod's from its copy."""
    out = set()
    for pattern in _FORMER_PROVIDER_LOGIN_RES:
        for m in pattern.finditer(text or ''):
            out.update(m.groups())
    return out


def _hostname(url):
    """The host of `url` lowercased, None when it has none."""
    if not url or '://' not in url:
        return None
    try:
        return (urlsplit(url).hostname or '').lower() or None
    except ValueError:
        return None


def _sweepable_host(host):
    """A host worth sweeping by name: it has a dot (a single-label name is an ordinary word,
    and identifies nobody) and is not an address, which the address sweep decides on."""
    host = (host or '').strip().lower()
    if host.count(':') == 1:
        host = host.split(':')[0]   # a stored host may carry its port
    host = host.rstrip('.')
    tld = host.rsplit('.', 1)[-1]
    # A real host ends in a name of letters ("2.5" and "e.g" do not).
    if '.' not in host or host == 'localhost' or len(tld) < 2 or not (
            tld.isalpha() or tld.startswith('xn--')):
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        return host


def _provider_hosts(context_text):
    """Every provider host this install knows of, plus every host one of `context_text`'s lines
    names: the hosts an account or a login lists, the hosts in an account's, a lineup's, a
    guide source's, a channel's and a recording's address, and the host each segment, check
    and play was carried on. A bare host in an alert or a log line is the provider's identity
    as much as a URL is, and the URL redaction never sees one (dev/changelog/2061)."""
    from sqlalchemy import case, func
    from .database import (AccountHost, EpgSource, LoginHost, OutputFeedPlayStretch,
                           ProviderLineup)
    hosts = set()
    for model in (AccountHost, LoginHost, RecordingSegment, ChannelTest, OutputFeedPlayStretch):
        hosts.update(h for (h,) in db.session.query(model.host).filter(
            model.host.isnot(None)).distinct())
    urls = []
    for base, m3u, epg, origin, stream_host in Account.query.with_entities(
            Account.base_url, Account.m3u_url, Account.epg_url, Account.provider_stream_origin,
            Account.stream_host).all():
        urls.extend((base, m3u, epg, origin))
        hosts.add(stream_host)
    urls.extend(u for (u,) in db.session.query(ProviderLineup.url))
    urls.extend(u for (u,) in db.session.query(EpgSource.url).filter(EpgSource.url.isnot(None)))
    urls.extend(u for (u,) in db.session.query(Recording.url).filter(Recording.url.isnot(None)))
    hosts.update(_hostname(u) for u in urls)
    # Six figures of rows on a real install and a handful of origins, so SQLite cuts each
    # address down to its origin and hands back the distinct ones (0.1 s on 300k rows, where
    # reading every address here took 0.85 s, which the MCP log tool paid per call).
    url = Channel.stream_url
    after = func.substr(url, func.instr(url, '://') + 3)
    slash = func.instr(after, '/')
    origin = case((slash > 0, func.substr(url, 1, func.instr(url, '://') + 1 + slash)),
                  else_=url)
    hosts.update(_hostname(o) for (o,) in db.session.query(origin).distinct())
    for pattern in _HOST_IN_LINE_RES:
        hosts.update(m.group(1) for m in pattern.finditer(context_text or ''))
    return sorted({h for h in map(_sweepable_host, hosts) if h})


def _provider_login_pseudonyms(context_text):
    """(name, pseudonym) for every provider username a bundle may name. A login's username,
    and its name when that is a username too (a login listed from a playlist is named by its
    username, `Login.name`), become `<provider login N>`; an account's own username that no
    login has, `<account N username>`; a username a carrier stamp or one of `context_text`'s
    lines still names, `<former provider login N>`. A name a person gave a login ("main") is a
    label, not a credential, and is never swept."""
    from .database import AccountStatLoginDay, Login, OutputFeedPlayStretch
    pairs, known, labels = [], set(), set()
    for row in Login.query.order_by(Login.id).all():
        pseudo = f'<provider login {row.id}>'
        names = [row.username]
        if row.playlist_account_id is not None or row.name == row.username:
            names.append(row.name)
        else:
            labels.add(row.name)
        for name in names:
            if name and name not in known:
                pairs.append((name, pseudo))
                known.add(name)
    for acct_id, username in Account.query.with_entities(Account.id, Account.username).all():
        if username and username not in known:
            pairs.append((username, f'<account {acct_id} username>'))
            known.add(username)
    former = set()
    for model in (RecordingSegment, ChannelTest, OutputFeedPlayStretch, AccountStatLoginDay):
        former.update(n for (n,) in db.session.query(model.login_name).filter(
            model.login_name.isnot(None)).distinct())
    former |= usernames_named_in(context_text)
    former = {n.strip() for n in former if n and n.strip()} - known - labels
    pairs.extend((name, f'<former provider login {n}>')
                 for n, name in enumerate(sorted(former), start=1))
    return pairs


def _install_name_pairs():
    """(name, pseudonym, whole_word) for the names besides the accounts' that a person or a
    provider wrote and the names-hidden mode takes out of free text: a converted account's old
    name (an account name, swept as one), and every provider's, lineup's and guide source's.
    A provider's name is routinely the brand itself ("Strong"), and an ordinary word as often,
    so those are swept only as the whole word with its own capitals (dev/changelog/2061)."""
    from .database import EpgSource, LineupConversion, Provider, ProviderLineup
    out = [(name, f'account {acct_id}', False) for acct_id, name in
           db.session.query(LineupConversion.account_id, LineupConversion.account_name)]
    out += [(name, f'provider {pid}', True) for pid, name in
            db.session.query(Provider.id, Provider.name)]
    out += [(name, f'lineup {lid}', True) for lid, name in
            db.session.query(ProviderLineup.id, ProviderLineup.name)]
    out += [(name, f'guide source {sid}', True) for sid, name in
            db.session.query(EpgSource.id, EpgSource.name)]
    return out


def _any_in(needles, text):
    return any(needle in text for needle in needles)


def _hold_index(n):
    out = ''
    while True:
        n, digit = divmod(n, _HOLD_RADIX)
        out = chr(_HOLD_BASE + digit) + out
        if not n:
            return out


def _held_index(chars):
    n = 0
    for ch in chars:
        n = n * _HOLD_RADIX + (ord(ch) - _HOLD_BASE)
    return n


def _alternation(names, flags=0, word=True):
    """One pattern matching any of `names`, longest first so a name that is a prefix of
    another never wins over it. Whole word, where a name's own first and last characters
    allow a word boundary. One pattern rather than one per name: every string in the bundle
    passes through it, tens of megabytes of them."""
    parts = []
    for name in sorted(set(names), key=lambda n: (-len(n), n)):
        part = re.escape(name)
        if word:
            if name[0].isalnum() or name[0] == '_':
                part = r'(?<!\w)' + part
            if name[-1].isalnum() or name[-1] == '_':
                part += r'(?!\w)'
        parts.append(part)
    return re.compile('|'.join(parts), flags) if parts else None


class _Sanitizer:
    """The one text transform every string in the bundle passes through: URL redaction,
    plus - unless the user opted into real names - substitution of every account name
    with a stable pseudonym wherever it appears.

    The sweep exists because pseudonymizing the accounts.name column is not enough.
    Around twenty alert types in app/accounts.py title themselves f'{account.name}: ...',
    so the same string reaches the bundle again through alerts.json,
    recording_events.json, account_sync_logs.json and the dvr.log tail; on the install
    this was measured against, 21 alert rows and 9 recording-event rows carried one
    (dev/changelog/840).

    Channel names are deliberately NOT swept, only pseudonymized in their own columns.
    There are six figures of them and most are ordinary words ('News', 'Sports', 'HD'),
    so a substring sweep over that set would carve holes in every free-text value in the
    bundle rather than protect anything. meta.json states that limit rather than leaving
    a reader to assume the sweep was total.
    """

    # An account name shorter than this is a substring of ordinary English ('TV', 'A'),
    # so sweeping it would corrupt the text it was meant to protect. Such a name is
    # counted and disclosed in meta.json instead of swept. Its column is still
    # pseudonymized - only the free-text sweep skips it.
    MIN_SWEEPABLE_LEN = 4
    MIN_LOGIN_SWEEPABLE_LEN = 3

    def __init__(self, accounts, include_names=False, logins=(), provider_logins=(), hosts=(),
                 names=()):
        """`logins` is (username, pseudonym) pairs from _login_pseudonyms(): swept in both
        modes, since the names opt-in is for the provider's identity and a login's username is
        a person's. `provider_logins` (_provider_login_pseudonyms()) and `hosts`
        (_provider_hosts()) are swept in both modes too: a provider username is half a
        credential and a host is what the URL redaction removes in both. `names`
        (_install_name_pairs()) only when names are hidden, as the account names are."""
        self.include_names = include_names
        self.swept = 0
        self.skipped_short = 0
        self.home_dirs_swept = 0
        self.logins_swept = 0
        self.logins_context_only = 0
        self.provider_logins_swept = 0
        self.provider_logins_in_strings_only = 0
        self.provider_logins_not_swept = 0
        self.sql_parameters_withheld = 0
        self.names_swept = 0
        self.names_not_swept = 0
        self._held = []
        self._addresses = {}
        self._hosts = {}
        self._host_re = _alternation(hosts, re.IGNORECASE)
        # Leading '.' and '-' stay outside: a known host inside a longer one is a different host.
        if self._host_re is not None:
            self._host_re = re.compile(r'(?<![\w.-])(?:' + self._host_re.pattern + r')'
                                       r'(?![\w-]|\.[\w-])', re.IGNORECASE)
        # Provider usernames: three characters or more, as a whole word. One made only of
        # digits (common with providers) is swept inside a value but never across serialized
        # JSON, where it would rewrite an equal number; one shorter than that is too likely to
        # be an ordinary word or number, and is counted.
        self._provider_login_names = {}
        words, digits = [], []
        for name, pseudo in provider_logins:
            name = (name or '').strip()
            if not name or name.casefold() in self._provider_login_names:
                continue
            self._provider_login_names[name.casefold()] = pseudo
            if name.isdecimal() and len(name) >= 6:
                digits.append(name)
                self.provider_logins_in_strings_only += 1
            elif len(name) < self.MIN_LOGIN_SWEEPABLE_LEN or name.isdecimal():
                self.provider_logins_not_swept += 1
            else:
                words.append(name)
        self._provider_login_re = _alternation(words, re.IGNORECASE)
        self._provider_login_digits_re = _alternation(digits)
        # A substring test before each pattern: the bundle hands this hundreds of thousands
        # of values, almost none naming anything, and a test is far cheaper than a search.
        self._login_needles = tuple({n.casefold() for n in words})
        self._digit_needles = tuple(set(digits))
        self._host_needles = tuple({h.casefold() for h in hosts})
        self._whole_names, self._part_names = {}, {}
        whole, part = [], []
        for name, pseudo, whole_word in names:
            name = (name or '').strip()
            if not name:
                continue
            if name.isdecimal() or name.lower() in _PLAIN_WORDS:
                self.names_not_swept += 1
            elif whole_word and len(name) >= self.MIN_LOGIN_SWEEPABLE_LEN:
                self._whole_names.setdefault(name, pseudo)
                whole.append(name)
            elif not whole_word and len(name) >= self.MIN_SWEEPABLE_LEN:
                self._part_names.setdefault(name.casefold(), pseudo)
                part.append(name)
            else:
                self.names_not_swept += 1
        self._whole_name_re = _alternation(whole)
        self._part_name_re = _alternation(part, re.IGNORECASE, word=False)
        self._whole_needles = tuple(set(whole))
        self._part_needles = tuple({n.casefold() for n in part})
        self._login_names = {}
        login_pairs = []
        for username, pseudo in logins:
            username = (username or '').strip()
            if not username:
                continue
            self._login_names[username] = pseudo
            # Swept everywhere only as a whole word, so 'dave' does not carve 'davenport'; that
            # makes three characters enough, where an account name's substring sweep needs four.
            # A name of only digits would match every equal number, a JSON value's included.
            if len(username) < self.MIN_LOGIN_SWEEPABLE_LEN or username.isdecimal():
                self.logins_context_only += 1
                continue
            login_pairs.append((username, pseudo))
        # A username may start or end with punctuation, where a word boundary never matches.
        self._login_pairs = [
            (re.compile(('(?<!\\w)' if name[0].isalnum() or name[0] == '_' else '')
                        + re.escape(name)
                        + ('(?!\\w)' if name[-1].isalnum() or name[-1] == '_' else ''),
                        re.IGNORECASE), pseudo)
            for name, pseudo in sorted(login_pairs, key=lambda p: -len(p[0]))]
        self._pseudonyms = {}
        pairs = []
        for acct in accounts:
            self._pseudonyms[acct.id] = f'account {acct.id}'
            name = (acct.name or '').strip()
            if not name:
                continue
            if len(name) < self.MIN_SWEEPABLE_LEN:
                self.skipped_short += 1
                continue
            pairs.append((name, self._pseudonyms[acct.id]))
        # Longest first, so an account name that is a prefix of another is replaced
        # whole instead of leaving a mangled remainder behind.
        self._pairs = [(re.compile(re.escape(name), re.IGNORECASE), pseudo)
                       for name, pseudo in sorted(pairs, key=lambda p: -len(p[0]))]

    def _hold(self, pseudo):
        """`pseudo`, held out of the text until text() ends (_HELD_RE)."""
        self._held.append(pseudo)
        return _HOLD_OPEN + _hold_index(len(self._held) - 1) + _HOLD_CLOSE

    def _release(self, text):
        def put_back(match):
            i = _held_index(match.group(1))
            # Text that already held such characters is left as it came.
            return self._held[i] if i < len(self._held) else match.group(0)
        return _HELD_RE.sub(put_back, text)

    def _login_in_line(self, match):
        pseudo = self._login_names.get(match.group(2))
        if pseudo is None:
            return match.group(0)
        self.logins_swept += 1
        return match.group(1) + self._hold(pseudo) + match.group(3)

    def _address(self, match):
        """An internet address becomes '<address N>', the same N for the same address
        throughout the bundle, so a reader can still follow one player. A home-network,
        loopback or other non-public address is kept: it helps a diagnosis and identifies
        nobody. A trailing dot or colon is a sentence's, not the address's."""
        text = match.group(0)
        bare = text.rstrip('.')
        try:
            ip = ipaddress.ip_address(bare)
        except ValueError:
            # 'from 2607:f8b0::200e: Alpha playing' - the colon after it is the sentence's.
            if not bare.endswith(':'):
                return text
            bare = bare[:-1]
            try:
                ip = ipaddress.ip_address(bare)
            except ValueError:
                return text
        mapped = getattr(ip, 'ipv4_mapped', None)
        if mapped is not None:
            ip = mapped
        if not ip.is_global:
            return text
        key = str(ip)
        if key not in self._addresses:
            self._addresses[key] = f'<address {len(self._addresses) + 1}>'
        return self._hold(self._addresses[key]) + text[len(bare):]

    @property
    def addresses_masked(self):
        """How many different internet addresses were masked."""
        return len(self._addresses)

    def _host(self, match):
        """A known host becomes '<host N>', the same N for the same host throughout."""
        key = match.group(0).casefold()
        if key not in self._hosts:
            self._hosts[key] = f'<host {len(self._hosts) + 1}>'
        return self._hold(self._hosts[key])

    @property
    def hosts_masked(self):
        """How many different provider hosts were masked."""
        return len(self._hosts)

    # A pattern compiled IGNORECASE can match text whose casefold() differs from the name's
    # in a rare character, so a lookup that misses still replaces, with the kind of pseudonym.
    def _provider_login(self, match):
        self.provider_logins_swept += 1
        return self._hold(self._provider_login_names.get(
            match.group(0).casefold(), '<provider login>'))

    def _whole_name(self, match):
        self.names_swept += 1
        return self._hold(self._whole_names[match.group(0)])

    def _part_name(self, match):
        self.names_swept += 1
        return self._hold(self._part_names.get(match.group(0).casefold(), 'an account'))

    def _sql_parameters(self, _match):
        self.sql_parameters_withheld += 1
        return self._hold(SQL_PARAMETERS_WITHHELD)

    def account_name(self, acct):
        return acct.name if self.include_names else self._pseudonyms.get(
            acct.id, f'account {acct.id}')

    def text(self, value, serialized=False):
        """Redact URLs and SQL statement values, sweep home-directory usernames, mask
        internet addresses, sweep the providers' hosts and the IPTV output's and the
        providers' login usernames, then sweep account and other names. What each sweep puts
        in is held out of the text until the end, so no later sweep matches inside it.

        `serialized` is the belt-and-braces pass over a file's serialized JSON, whose every
        string the per-value pass has already swept: it runs only the sweeps that cannot
        match a pseudonym or a JSON word (URLs, SQL values, home folders, addresses), since
        a name or a username matched there could rewrite a pseudonym, a key or a number.

        Every sweep but the names' runs in both modes. The names opt-in is for the provider's
        identity, which can matter to a diagnosis; the OS username, a login, a provider's host
        and a player's home address never do."""
        out = redact_urls_in_text(value)
        if not out:
            return out
        self._held = []
        sql = _SQL_PARAMETERS_SERIALIZED_RE if serialized else _SQL_PARAMETERS_RE
        out = sql.sub(self._sql_parameters, out)
        out, count = _HOME_DIR_RE.subn(
            lambda m: m.group(1) + '/' + self._hold(HOME_USER_PSEUDONYM), out)
        self.home_dirs_swept += count
        out = _IPV4_RE.sub(self._address, out)
        out = _IPV6_RE.sub(self._address, out)
        if serialized:
            return self._release(out)
        low = out.casefold()
        # First: a host can hold a username or a name, and would then not be found whole.
        if self._host_re is not None and _any_in(self._host_needles, low):
            out = self._host_re.sub(self._host, out)
        for pattern in _LOGIN_IN_LINE_RES:
            out = pattern.sub(self._login_in_line, out)
        for pattern, pseudo in self._login_pairs:
            out, count = pattern.subn(lambda m, p=pseudo: self._hold(p), out)
            self.logins_swept += count
        if self._provider_login_re is not None and _any_in(self._login_needles, low):
            out = self._provider_login_re.sub(self._provider_login, out)
        if self._provider_login_digits_re is not None and _any_in(self._digit_needles, out):
            out = self._provider_login_digits_re.sub(self._provider_login, out)
        if self.include_names:
            return self._release(out)
        if self._part_name_re is not None and _any_in(self._part_needles, low):
            out = self._part_name_re.sub(self._part_name, out)
        for pattern, pseudo in self._pairs:
            out, count = pattern.subn(lambda m, p=pseudo: self._hold(p), out)
            self.swept += count
        if self._whole_name_re is not None and _any_in(self._whole_needles, out):
            out = self._whole_name_re.sub(self._whole_name, out)
        return self._release(out)


def _redact_deep(value, sanitizer):
    """Sanitize every string reachable from `value`, returning a new structure.

    This has to run on the values rather than on the JSON they serialize into: a
    newline inside a JSON string literal is the two characters '\\' and 'n', neither of
    which terminates _ANY_SCHEME_URL_RE's [^\\s'"<>()\\[\\]]+ run, so a redactor pointed
    at the serialized blob consumes the line break and everything up to the next real
    space - deleting the first line of any traceback that follows a URL.
    """
    if isinstance(value, str):
        return sanitizer.text(value)
    if isinstance(value, dict):
        return {_redact_deep(k, sanitizer): _redact_deep(v, sanitizer)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_deep(v, sanitizer) for v in value]
    return value


def _redacted_default(obj, sanitizer):
    """json.dumps fallback for a value _redact_deep passed over as an opaque scalar.

    Its str() is produced during serialization, after the deep pass has already run, so
    a URL inside a custom type's repr would otherwise reach the zip unredacted.
    """
    return sanitizer.text(str(obj))


def _row_to_dict(row):
    """Every column of `row`, generic column introspection so a schema change is picked
    up automatically rather than needing a hand-maintained field list. No per-field URL
    masking here - the write-time choke point handles that uniformly."""
    # Read through the mapper: a column's attribute is not always named as the column is
    # (a column kept in the table under a `legacy_` attribute, dev/changelog/2039).
    mapper = row.__mapper__
    return {col.name: _json_value(getattr(row, mapper.get_property_by_column(col).key))
            for col in row.__table__.columns}


def _account_to_dict(acct, sanitizer):
    out = {name: _json_value(getattr(acct, name)) for name in _ACCOUNT_FIELDS}
    out['name'] = sanitizer.account_name(acct)
    for name in SECRET_ACCOUNT_FIELDS:
        value = getattr(acct, name, None)
        if name in _ACCOUNT_URL_SECRET_FIELDS:
            out[name] = value   # URL field - write-time redaction handles it
        else:
            out[name] = '***' if value else value
    return out


def _group_to_dict(group, sanitizer):
    """Every column of a channel group, with its user-chosen name pseudonymized.

    A group name is the same class of string as a channel name (dev/changelog/840): the
    user typed it, and it can carry a provider's brand. It follows the channel rule
    rather than the account one - pseudonymized in its own column, not swept out of free
    text, because there are few of them and they are ordinary words ('Sports', 'News'), so
    a substring sweep would carve holes in the text it was meant to protect. meta.json
    states that limit rather than leaving a reader to assume the sweep was total.
    """
    out = _row_to_dict(group)
    if not sanitizer.include_names:
        out['name'] = f'merged channel {group.id}'
    return out


class _PathStatter:
    """One os.stat() per path the bundle already names, emitted beside it.

    Deliberately I/O in a per-row loop, which everywhere else in this app is a defect
    (CLAUDE.md): the tables carrying paths are activity-scaled and therefore bounded by
    what the user did, and the answer is not derivable from the database at all. It is
    also the single most actionable fact in a report about a recording that went wrong -
    "retry the conversion" and "it is gone, re-record" are different advice.

    Two failure directions, told apart on purpose. A missing file is an ANSWER
    (exists: false), not an error - a wiped output directory is exactly what the reader
    is trying to learn. Any other OSError is a broken environment: /dvr is a network
    mount that has genuinely answered with a stale file handle mid-task, so hard errors
    trip a circuit breaker rather than letting a dead mount charge the export thousands
    of failing syscalls. Either way the export continues and meta.json reports what the
    pass managed to do.
    """

    MAX_CONSECUTIVE_ERRORS = 25

    def __init__(self):
        self.checked = 0
        self.errors = 0
        self.stopped = False
        self._consecutive = 0

    def stat(self, path):
        if not path:
            return None
        if self.stopped:
            return {'exists': None, 'error': (
                f'not checked: the stat pass stopped after '
                f'{self.MAX_CONSECUTIVE_ERRORS} consecutive failures')}
        try:
            size = os.stat(path).st_size
        except FileNotFoundError:
            self._consecutive = 0
            self.checked += 1
            return {'exists': False}
        except OSError as exc:
            self.errors += 1
            self._consecutive += 1
            if self._consecutive >= self.MAX_CONSECUTIVE_ERRORS:
                self.stopped = True
            return {'exists': None, 'error': str(exc)}
        self._consecutive = 0
        self.checked += 1
        return {'exists': True, 'size_bytes': size}

    def disclosure(self):
        out = {'paths_checked': self.checked, 'paths_erroring': self.errors}
        if self.stopped:
            out['stopped_early'] = (
                f'Stopped after {self.MAX_CONSECUTIVE_ERRORS} consecutive failures - the '
                'storage the remaining paths live on is probably unreachable. Paths after '
                'that point carry no answer rather than a wrong one.')
        return out


# /proc/meminfo keys worth reporting, and the JSON name each becomes. Values there are
# in kB regardless of the unit column, so each is multiplied up to bytes.
_MEMINFO_FIELDS = {
    'MemTotal': 'memory_total_bytes',
    'MemAvailable': 'memory_available_bytes',
    'SwapTotal': 'swap_total_bytes',
    'SwapFree': 'swap_free_bytes',
}


def _runtime_environment():
    """How this install is deployed, which no table records and every report depends on.

    A traceback reads completely differently depending on the answer. A PermissionError on
    a file inside the application tree is a broken install on a bare-metal host and an
    ordinary consequence of the container layout on a containerized one - /app is root-owned
    there while the app deliberately runs as an unprivileged PUID, so a file that arrived
    without world-read is unopenable and nothing else in the app is affected
    (dev/changelog/981). Without these three values a reader cannot tell those apart, and
    platform.platform() does not answer it: inside a container it reports the host's kernel.

    Deliberately no absolute paths. The symlink targets are the container's own fixed paths
    and identify nobody, while an install root is routinely a home directory carrying the
    user's name - which is the identity the rest of this module exists to remove.
    """
    out = {'containerized': bool(os.environ.get('CHANNELBIN_DOCKER'))}
    for name, fn in (('uid', 'getuid'), ('gid', 'getgid')):
        getter = getattr(os, fn, None)
        if getter is not None:
            out[name] = getter()
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name, rel in (('config_yaml_symlink', 'config.yaml'), ('instance_symlink', 'instance')):
        path = os.path.join(base, rel)
        try:
            # None on a normal install, where neither is a symlink. Inside the container both
            # must point into /config or an image upgrade silently discards what lives there.
            out[name] = os.readlink(path) if os.path.islink(path) else None
        except OSError as exc:
            out[name] = f'unreadable: {exc}'
    return out


def _host_resources():
    """What the host had left - the numbers that let a remote reader say anything about a
    machine that died mid-recording.

    Every value is individually optional and individually guarded. /proc is Linux-only
    and os.getloadavg() is not universal, so a missing key here means "this host could
    not answer", never a failed bundle - and nothing is added to requirements.txt for it.
    """
    out = {}
    cpus = os.cpu_count()
    if cpus:
        out['cpu_count'] = cpus
    try:
        out['load_average'] = [round(v, 2) for v in os.getloadavg()]
    except OSError:
        pass    # not available on this platform - reported by its absence
    try:
        with open('/proc/meminfo') as fh:
            for line in fh:
                key, _, rest = line.partition(':')
                name = _MEMINFO_FIELDS.get(key.strip())
                if not name:
                    continue
                value = rest.strip().split(' ', 1)[0]
                if value.isdecimal():
                    out[name] = int(value) * 1024
    except OSError:
        pass    # non-Linux host, or /proc not mounted
    try:
        with open('/proc/uptime') as fh:
            out['uptime_seconds'] = int(float(fh.read().split()[0]))
    except (OSError, ValueError, IndexError):
        pass    # same, plus a defensive guard on the file's shape
    try:
        with open('/proc/sys/kernel/random/boot_id') as fh:
            # Regenerated on every boot, so it identifies this run of the host and not
            # the host itself: two bundles sharing one means the machine did not restart
            # between them, which is the question it is here to answer.
            out['boot_id'] = fh.read().strip()
    except OSError:
        pass
    return out


def _apscheduler_jobs():
    """The scheduler's persisted jobs, id and next run time only.

    Not an ORM model - APScheduler owns this table through scheduler.py's
    SQLAlchemyJobStore - so it is read with raw SQL against the session's own bind, and
    its absence is a fact to report rather than an error: no table means the scheduler
    has never run on this database.
    """
    from sqlalchemy import inspect as sa_inspect, text
    if not sa_inspect(db.session.get_bind()).has_table('apscheduler_jobs'):
        return {'note': _APSCHEDULER_NOTE, 'job_count': 0, 'jobs': [],
                'table_missing': 'No apscheduler_jobs table - the scheduler has never '
                                 'started against this database.'}
    rows = db.session.execute(text(
        'SELECT id, next_run_time FROM apscheduler_jobs ORDER BY next_run_time')).all()
    jobs = []
    for job_id, next_run in rows:
        when = parse_epoch_utc(next_run)
        jobs.append({
            'id': job_id,
            # None where APScheduler has paused the job: it keeps the row and clears the
            # time, which is precisely the shape a "my recording never started" report is
            # about, so it must survive as a null rather than be dropped.
            'next_run_time': iso_or_none(when),
        })
    return {'note': _APSCHEDULER_NOTE, 'job_count': len(jobs), 'jobs': jobs}


def _channel_event_rows():
    """(total row count, the newest _CHANNEL_EVENT_LIMIT rows oldest-first).

    Ordered newest-first by the query and reversed, so the window is the most recent
    events - a report is about something that just happened - while reading forwards like
    a log. See _CHANNEL_EVENT_LIMIT for why this one activity table is capped at all.
    """
    total = ChannelEvent.query.count()
    rows = (ChannelEvent.query
            .order_by(ChannelEvent.timestamp.desc(), ChannelEvent.id.desc())
            .limit(_CHANNEL_EVENT_LIMIT).all())
    rows.reverse()
    return total, rows


def _channel_pseudonyms(channels):
    """Stable pseudonyms for the channel columns that carry user- or provider-authored
    text, built in one pass over rows already in memory (no per-row query or config
    read - see CLAUDE.md's no-hidden-I/O rule).

    `name` is keyed on the channel's own id, which is unique by definition and stable
    across bundles from one install, so two bundles from the same user still line up.
    `category_name` and `epg_channel_id` are keyed on an index over their distinct
    values, sorted so the numbering is deterministic, because what makes them
    diagnostic is equality - do these 400 channels share a category, is this EPG id set
    and does it collide - rather than the text itself.
    """
    categories = sorted({c.category_name for c in channels if c.category_name})
    epg_ids = sorted({c.epg_channel_id for c in channels if c.epg_channel_id})
    return (
        {value: f'category {i}' for i, value in enumerate(categories, 1)},
        {value: f'epg {i}' for i, value in enumerate(epg_ids, 1)},
    )


def _channel_to_dict(ch, sanitizer, categories, epg_ids):
    out = {name: _json_value(getattr(ch, name)) for name in _CHANNEL_FIELDS}
    if not sanitizer.include_names:
        out['name'] = f'channel {ch.id}'
        if ch.category_name:
            out['category_name'] = categories[ch.category_name]
        if ch.epg_channel_id:
            out['epg_channel_id'] = epg_ids[ch.epg_channel_id]
    return out


def _implicated_channel_ids():
    """Ids of the channels something else in this bundle points at.

    One batched DISTINCT query per source plus one pass over the recording events
    already in memory - never a lookup per channel. The full table is six figures on a
    real install, so anything shaped like a per-row query here is the no-hidden-I/O
    defect at 137k x scale (CLAUDE.md).
    """
    ids = set()
    for model, column in _CHANNEL_ID_SOURCES:
        rows = db.session.query(column).filter(column.isnot(None)).distinct().all()
        ids.update(row[0] for row in rows)

    events = (RecordingEvent.query
              .filter(RecordingEvent.event_type.in_((GROUP_MEMBER_SELECTED, GROUP_FAILOVER)))
              .all())
    for ev in events:
        try:
            extra = json.loads(ev.extra_data) if ev.extra_data else {}
        except (ValueError, TypeError):
            continue
        if not isinstance(extra, dict):
            continue
        for key in _EVENT_CHANNEL_KEYS:
            value = extra.get(key)
            if isinstance(value, int):
                ids.add(value)
    return ids


def _url_shape(url):
    """(scheme, extension) for a stream URL - everything about it that survives having
    its host and path redacted away. Either half is None when the URL does not have one;
    an extension outside _URL_EXTENSIONS is reported as None rather than passed through,
    since it is far more likely to be a piece of a hostname than a media container."""
    if not url:
        return None, None
    match = _URL_SCHEME_RE.match(url)
    if not match:
        return None, None
    scheme = match.group(1).lower()
    path = url[match.end():].split('?', 1)[0].split('#', 1)[0]
    last = path.rsplit('/', 1)[-1]
    ext = last.rsplit('.', 1)[-1].lower() if '.' in last else None
    return scheme, (ext if ext in _URL_EXTENSIONS else None)


def _channel_aggregate():
    """Every channel counted by the facets that stay diagnostic after redaction.

    Counts cover the whole table, the individually-shipped rows included, so the totals
    answer "how many channels does this install have, and of what shape" honestly rather
    than describing the leftovers. On the 137,283-channel install this was measured
    against, the result is 20 rows.

    Reads five columns rather than whole Channel objects, streamed, because materializing
    six figures of ORM instances to count them is the cost this whole change exists to
    remove.
    """
    query = db.session.query(
        Channel.account_id, Channel.stream_url, Channel.in_guide,
        Channel.test_enabled, Channel.is_duplicate_stream,
    ).yield_per(1000)

    counts = Counter()
    total = 0
    for account_id, stream_url, in_guide, test_enabled, is_dup in query:
        scheme, ext = _url_shape(stream_url)
        counts[(account_id, scheme, ext, bool(in_guide),
                bool(test_enabled), bool(is_dup))] += 1
        total += 1

    rows = [{
        'account_id': key[0],
        'url_scheme': key[1],
        'url_extension': key[2],
        'in_guide': key[3],
        'test_enabled': key[4],
        'is_duplicate_stream': key[5],
        'count': count,
    } for key, count in counts.items()]
    # Deterministic order so two bundles from one install diff cleanly. None sorts
    # against a string in Python 3, hence the '' stand-ins in the key only.
    rows.sort(key=lambda r: (r['account_id'], r['url_scheme'] or '',
                             r['url_extension'] or '', r['in_guide'],
                             r['test_enabled'], r['is_duplicate_stream']))
    return total, rows


def _sweep_disclosure(sanitizer):
    """What the sweeps that run in both modes withheld: home-directory usernames, IPTV
    output logins and internet addresses."""
    return {
        'home_directory_usernames_swept': sanitizer.home_dirs_swept,
        'home_directory_note': (
            f'The user name in every /home/<name> or /Users/<name> path is replaced with '
            f'{HOME_USER_PSEUDONYM}, in both modes. The rest of each path is kept.'),
        'iptv_output_login_usernames_swept': sanitizer.logins_swept,
        'iptv_output_login_usernames_swept_only_where_a_line_names_a_login':
            sanitizer.logins_context_only,
        'iptv_output_login_note': (
            'Every IPTV output login username (output_feed_logins.username, and a former '
            'login\'s name that output_feed_plays.feed_login or a log line still carries) is '
            'replaced as a whole word wherever it appears, in both modes: <login N> by the '
            f'login\'s id, <former login N>. A username shorter than {sanitizer.MIN_LOGIN_SWEEPABLE_LEN} '
            'characters or made only of digits would match ordinary words and numbers, so it is '
            'replaced only where a line names it as a login ("on login <name>"), and counted '
            'above. A username someone typed wrongly is not a login, and is not swept.'),
        'internet_addresses_masked': sanitizer.addresses_masked,
        'internet_address_note': (
            'Every public internet address (an IPTV player\'s, a provider server\'s) is replaced '
            'with <address N>, the same N for the same address throughout the bundle, in both '
            'modes. Home-network, loopback and other non-public addresses are kept.'),
        'provider_login_usernames_swept': sanitizer.provider_logins_swept,
        'provider_login_usernames_swept_only_inside_values':
            sanitizer.provider_logins_in_strings_only,
        'provider_login_usernames_too_short_to_sweep': sanitizer.provider_logins_not_swept,
        'provider_login_note': (
            'Every IPTV provider username (each login\'s, each account\'s, a login\'s name when '
            'it is its username, and one a recording, a check, a play or a line about a '
            'playlist\'s login still names) is replaced as a whole word wherever it appears, in '
            'both modes: <provider login N> by the login\'s id, <account N username>, <former '
            'provider login N>. One made only of digits is replaced inside each value but never '
            'across the serialized files; one shorter than '
            f'{sanitizer.MIN_LOGIN_SWEEPABLE_LEN} characters, or of digits and shorter than 6, '
            'would match ordinary words and numbers, so it is not replaced and is counted above. '
            'A name someone gave a login ("main") is a label, not a username, and is kept.'),
        'provider_hosts_masked': sanitizer.hosts_masked,
        'provider_host_note': (
            'Every host this install knows a provider by (an account\'s or a login\'s host list, '
            'the hosts in its accounts\', lineups\', guide sources\', channels\' and recordings\' '
            'addresses, the host each recording, check and play was carried on, and one a line '
            'names after "host") is replaced with <host N> wherever it appears without its '
            'address around it, the same N for the same host, in both modes. Every URL is '
            'redacted whole besides.'),
        'sql_parameter_lists_withheld': sanitizer.sql_parameters_withheld,
        'sql_parameter_note': (
            'The values printed under a failed database statement ("[parameters: ...]") are '
            'withheld in both modes: a row\'s values can hold a password or a username, and '
            'nothing here can tell which value is which. The statement itself is kept.'),
    }


def _redaction_disclosure(sanitizer):
    """What this bundle withheld and what it did not, stated in the bundle itself.

    Product principle 1: a filtered artifact must never present itself as the whole
    truth. A reader who finds 'account 2' where a name should be needs to know it was
    pseudonymized rather than empty, and a reader who trusts the sweep needs to know
    where it stops.
    """
    home = _sweep_disclosure(sanitizer)
    if sanitizer.include_names:
        return {
            'mode': 'names included at the user\'s request',
            'note': ('Real account and channel names are present in this bundle because '
                     'the user explicitly opted in. Every URL is still redacted.'),
            **home,
        }
    return {
        'mode': 'names pseudonymized',
        'pseudonymized_fields': [
            'accounts.name', 'channels.name', 'channels.category_name',
            'channels.epg_channel_id', 'channel_groups.name',
        ],
        'account_name_occurrences_swept_from_free_text': sanitizer.swept,
        'account_names_too_short_to_sweep_safely': sanitizer.skipped_short,
        'other_name_occurrences_swept_from_free_text': sanitizer.names_swept,
        'other_names_too_short_or_plain_to_sweep': sanitizer.names_not_swept,
        'other_names_note': (
            'Also swept out of free text: the old name of an account that became a lineup '
            '(as "account N", the way account names are), and every provider\'s, lineup\'s '
            'and guide source\'s name ("provider N", "lineup N", "guide source N"). Those '
            'three are often ordinary words, so each is replaced only as the whole word '
            'written with its own capitals. A name under 3 characters (4 for an account\'s), '
            'made only of digits, or that is null, true or false is not swept and is '
            'counted above.'),
        'known_limit': (
            'Channel and merged channel names are pseudonymized in their own columns but are not '
            'swept out of free-text values elsewhere (alert bodies, recording names, '
            'event details). There are too many of them and most are ordinary words, so '
            'a substring sweep would corrupt the text it was meant to protect. A channel '
            'or merged channel name the user typed into a recording title can therefore still '
            'appear here. The name an account had before it was renamed, and the name of '
            'an account deleted outright, are not kept anywhere, so neither is swept.'),
        **home,
    }


def _install_facts():
    """The version, platform and host facts, shared by meta.json and support_summary()."""
    # The app refuses to start if a pending migration's backup/apply fails (see
    # app/migrations.py), so by the time this route can be reached, the live DB's
    # PRAGMA user_version already equals CURRENT_SCHEMA_VERSION - no need for a second,
    # DB-querying code path just to re-derive the same number.
    from .config import load_config
    from .migrations import CURRENT_SCHEMA_VERSION
    cfg = load_config()
    return {
        'app_version': __version__,
        'schema_version': CURRENT_SCHEMA_VERSION,
        'config_version': cfg.get('config_version'),
        'python_version': sys.version,
        'platform': platform.platform(),
        'runtime': _runtime_environment(),
        'host': _host_resources(),
        # dvr.log is stamped in the process's local time and every database row in UTC, so
        # matching a log line to an event otherwise means guessing the offset.
        'log_clock': {'clock': 'process local time', 'utc_offset': time.strftime('%z'),
                      'tz_name': time.strftime('%Z')},
    }


def _build_meta(sanitizer, statter):
    facts = _install_facts()
    log_clock = facts.pop('log_clock')
    return {
        'generated_at': datetime.utcnow().isoformat(),
        **facts,
        'filesystem_check': statter.disclosure(),
        'log_clock': log_clock,
        'redactions': _redaction_disclosure(sanitizer),
    }


def _is_noise_record(source, message):
    """True for a dvr.log record the bundle's log tail should drop: HTTP access
    logging (werkzeug logs every request at INFO regardless of status) or a routine
    APScheduler job start/finish line. Both are high-volume and near-zero diagnostic
    value on their own - a job that actually raised logs a different message/level
    from the same source and survives this check untouched."""
    if source == 'werkzeug':
        return True
    if source == 'apscheduler.executors.default' and (
        message.startswith(_APSCHEDULER_ROUTINE_PREFIX)
        or (message.startswith('Job "') and message.endswith(_APSCHEDULER_ROUTINE_SUFFIX))
    ):
        return True
    return False


def _filter_log_noise(raw_lines, want):
    """Group `raw_lines` (oldest-first) into records - a timestamped header line plus
    any continuation lines that follow it (a traceback frame carries no timestamp of
    its own) - drop the noise records, and keep the last `want` surviving records.

    A continuation line takes the fate of the header it follows; one with no header
    yet in this scan window (the very first line of the window landed mid-traceback,
    or it never matched the log format at all) is kept as its own single-line record
    rather than silently discarded - there's no way to know what it belonged to. Only
    a line immediately following a genuine timestamped header counts as a
    continuation - otherwise a run of non-matching lines (or two adjacent single-line
    records neither of which matched) would collapse into one group instead of
    staying separate.

    Returns (kept_lines, kept_record_count, noise_record_count, total_record_count).
    """
    from .routes.logs import LOG_RE
    groups = []
    last_is_header = False
    for line in raw_lines:
        m = LOG_RE.match(line)
        if m:
            groups.append([_is_noise_record(m.group(3).strip(), m.group(4)), [line]])
            last_is_header = True
        elif last_is_header:
            groups[-1][1].append(line)
        else:
            groups.append([False, [line]])
    kept_groups = [g[1] for g in groups if not g[0]]
    noise_count = len(groups) - len(kept_groups)
    surviving = kept_groups[-want:] if len(kept_groups) > want else kept_groups
    out_lines = [line for group in surviving for line in group]
    return out_lines, len(surviving), noise_count, len(groups)


def _read_log_lines(log_path, backup_count):
    """The last _LOG_SCAN_LINES lines across the live log and its rotated backups,
    oldest-first, plus the names of the files they came from (oldest-first).

    The live file alone is not enough: dvr.log rotates every week or two, so right after a
    rotation it holds hours of history and the window collapsed to "since the last
    rotation" whatever the caps said. Recording 16's conversion made it into its bundle
    only because the rotation happened to fall before it (dev/changelog/1193).
    RotatingFileHandler rolls over between records, never inside one, so a record is never
    split across two files. An unreadable live file raises; a missing backup ends the walk.
    """
    from .routes.logs import _tail_lines
    lines, files = [], []
    for i in range(max(0, backup_count) + 1):
        if len(lines) >= _LOG_SCAN_LINES:
            break
        path = log_path if i == 0 else f'{log_path}.{i}'
        try:
            older = _tail_lines(path, _LOG_SCAN_LINES - len(lines))
        except FileNotFoundError:
            if i == 0:
                raise
            break
        except OSError as exc:
            if i == 0:
                raise
            log.warning('Support bundle: could not read rotated log %s: %s', path, exc)
            break
        lines = older + lines
        files.insert(0, os.path.basename(path))
    return lines, files


_BUNDLE_CLOCK_NOTE = 'every timestamp in the JSON files is UTC - meta.json "log_clock" gives the offset'
_SUMMARY_CLOCK_NOTE = 'about.log_clock gives the offset'


def _build_log_tail(want=None, clock_note=_BUNDLE_CLOCK_NOTE):
    """The last `want` application records of dvr.log (the bundle's _LOG_TAIL_LINES when
    None, read at call time), noise dropped, under a note saying what was kept. Unsanitized:
    every caller passes it through the sanitizer."""
    from .config import load_config
    if want is None:
        want = _LOG_TAIL_LINES
    logging_cfg = load_config().get('logging', {})
    log_path = logging_cfg.get('file')
    if not log_path:
        return '(logging.file is unset - app logs to stdout, not captured here)\n'
    try:
        raw_lines, files = _read_log_lines(log_path, logging_cfg.get('backup_count') or 0)
    except OSError as exc:
        return f'(could not read {log_path}: {exc})\n'
    kept_lines, kept_count, noise_count, total_records = _filter_log_noise(raw_lines, want)
    if not total_records:
        return '\n'.join(kept_lines) + '\n'
    note = (
        f'(kept the last {kept_count} application log records of {total_records} '
        f'scanned from {", ".join(files)}; dropped {noise_count} as werkzeug/APScheduler '
        f'routine noise. Timestamps are this process\'s local time; {clock_note})\n'
    )
    return note + '\n'.join(kept_lines) + '\n'


def log_records(want, keep=None, contains=None) -> dict:
    """dvr.log's application records for the MCP server's recent_log tool (app/mcp_tools.py):
    read across the rotated files as the bundle's tail is, routine noise dropped, each kept
    message through the bundle's sanitizer with names real, as support_summary() hands them
    out. `keep(record)` sees a record's raw ts, level and source and says whether it is
    wanted; `contains` is matched, ignoring case, against the sanitized message only, so a
    search can never confirm text the sanitizer took out. The last `want` matches, oldest
    first.

    {'records': [{'ts', 'level', 'source', 'message'}], 'matched', 'scanned',
    'noise_dropped', 'files', 'oldest_scanned', 'problem'}: `ts` is the process's local clock
    as written; `problem` says why nothing could be read, None when the file was read.
    """
    from .config import load_config
    from .routes.logs import _parse_lines
    out = {'records': [], 'matched': 0, 'scanned': 0, 'noise_dropped': 0, 'files': [],
           'oldest_scanned': None, 'problem': None}
    cfg = load_config()
    logging_cfg = cfg.get('logging', {})
    log_path = logging_cfg.get('file')
    if not log_path:
        out['problem'] = ('logging.file is unset, so ChannelBin logs to stdout and keeps no '
                          'log file to read')
        return out
    account_rows = _accounts_or_refuse()
    try:
        raw_lines, files = _read_log_lines(log_path, logging_cfg.get('backup_count') or 0)
    except OSError as exc:
        out['problem'] = _sanitizer_or_refuse(account_rows, True, cfg, '').text(
            f'could not read {log_path}: {exc}')
        return out
    sanitizer = _sanitizer_or_refuse(account_rows, True, cfg, '\n'.join(raw_lines))
    records = _parse_lines(raw_lines)
    needle = (contains or '').lower()
    matched = []
    for record in records:
        if _is_noise_record(record['source'], record['message']):
            out['noise_dropped'] += 1
            continue
        if keep is not None and not keep(record):
            continue
        if needle:
            record['message'] = sanitizer.text(record['message'])
            if needle not in record['message'].lower():
                continue
        matched.append(record)
    kept = matched[-want:] if want else []
    if not needle:
        # Only what is returned is sanitized when nothing searches the text.
        for record in kept:
            record['message'] = sanitizer.text(record['message'])
    out.update(records=kept, matched=len(matched), scanned=len(records), files=files,
               oldest_scanned=records[0]['ts'] if records else None)
    return out


def _accounts_or_refuse():
    """Every account, or a RuntimeError: without the list there is no way to sweep account
    names out of free text, so the caller must not build anything."""
    try:
        return Account.query.all()
    except Exception as exc:
        log.error('Support bundle: cannot read accounts, refusing to build: %s', exc)
        raise RuntimeError(
            'Support bundle export failed: the account list could not be read, so '
            f'account names could not be removed from the bundle ({exc})') from exc


def _logins_or_refuse(cfg, log_tail):
    """The IPTV output logins' pseudonyms, or a RuntimeError. Fatal for the same reason as
    the accounts: a friend's login in a posted bundle is the leak this sweep exists to stop
    (dev/changelog/1770)."""
    try:
        return _login_pseudonyms(cfg, log_tail or '')
    except Exception as exc:
        log.error('Support bundle: cannot read the IPTV output logins, refusing to build: %s',
                  exc)
        raise RuntimeError(
            'Support bundle export failed: the IPTV output logins could not be read, so '
            f'their usernames could not be removed from the bundle ({exc})') from exc


def _sanitizer_or_refuse(account_rows, include_names, cfg, log_text):
    """The sanitizer every surface here hands text through, or a RuntimeError: without the
    logins, the hosts and the names it cannot take them out, so the caller must not build
    anything (dev/changelog/2061). `log_text` is the dvr.log text the caller will hand it,
    read for names and hosts the database no longer holds."""
    logins = _logins_or_refuse(cfg, log_text)
    try:
        from .database import Alert
        context = '\n'.join([log_text or ''] + [
            f'{title}\n{body or ""}' for title, body in
            db.session.query(Alert.title, Alert.body)])
        provider_logins = _provider_login_pseudonyms(context)
        hosts = _provider_hosts(context)
        names = _install_name_pairs() if not include_names else ()
    except Exception as exc:
        log.error('Support bundle: cannot read the provider logins, hosts or names, refusing '
                  'to build: %s', exc)
        raise RuntimeError(
            'Support bundle export failed: the provider logins, hosts or names could not be '
            f'read, so they could not be removed from the bundle ({exc})') from exc
    return _Sanitizer(account_rows, include_names=include_names, logins=logins,
                      provider_logins=provider_logins, hosts=hosts, names=names)


#: What support_summary() can return, in the order it returns them.
SUMMARY_SECTIONS = ('about', 'readiness', 'settings', 'output_feed', 'log')
SUMMARY_LOG_RECORDS_DEFAULT = 100

_SUMMARY_REDACTIONS_NOTE = (
    'Every URL keeps its scheme and loses the rest. Account and channel names are real, as '
    'every other ChannelBin tool returns them.')
_SUMMARY_OUTPUT_FEED_NOTE = 'Times in this section are UTC.'


def support_summary(sections=SUMMARY_SECTIONS, log_records=SUMMARY_LOG_RECORDS_DEFAULT) -> dict:
    """The bundle's own pieces as data for the MCP server's support_summary tool
    (app/mcp_tools.py), through the same sanitizer and the same fail-closed reads.

    Recordings, events and the other whole tables are not here: a model reads those one
    recording at a time through the recording tools, and the whole of them is far more than
    a model's context holds. A section that fails is named in 'errors' and the rest still
    return, as a zip's files do. Account and channel names are real, because every other tool
    hands the AI app real names; every other sweep runs (dev/changelog/1812).
    """
    from .config import load_config
    account_rows = _accounts_or_refuse()
    log_tail = log_error = None
    if 'log' in sections:
        try:
            log_tail = _build_log_tail(log_records, _SUMMARY_CLOCK_NOTE)
        except Exception as exc:
            log.error('Support summary: dvr.log failed: %s', exc)
            log_error = exc
    cfg = load_config()
    sanitizer = _sanitizer_or_refuse(account_rows, True, cfg, log_tail)

    def readiness():
        from .readiness import evaluate
        return sanitizer.text(evaluate()['report'])

    def output_feed():
        from .output_feed import bundle_facts
        from .player_api import facts as player_api_facts
        return {'note': _SUMMARY_OUTPUT_FEED_NOTE,
                **_redact_deep(bundle_facts(cfg), sanitizer),
                # ChannelBin TV's way in plays through the output, so its counts sit with it.
                'player_api': player_api_facts(cfg)}

    def log_section():
        if log_error is not None:
            raise log_error
        return sanitizer.text(log_tail)

    def about():
        return {**_redact_deep(_install_facts(), sanitizer),
                'redactions': {'mode': 'names included', 'note': _SUMMARY_REDACTIONS_NOTE,
                               **_sweep_disclosure(sanitizer)}}

    builders = {
        'readiness': readiness,
        'settings': lambda: _redact_deep(mask_config(cfg), sanitizer),
        'output_feed': output_feed,
        'log': log_section,
        # Last: its disclosure counts what the other sections' sweeps removed.
        'about': about,
    }
    built, errors = {}, {}
    for name, build in builders.items():
        if name not in sections:
            continue
        try:
            built[name] = build()
        except Exception as exc:
            log.error('Support summary: %s failed: %s', name, exc)
            errors[name] = sanitizer.text(f'{type(exc).__name__}: {exc}')
    out = {name: built[name] for name in SUMMARY_SECTIONS if name in built}
    if errors:
        out['errors'] = errors
    return out


def build_support_bundle(include_names: bool = False) -> bytes:
    """Assemble the sanitized support bundle and return the zip's raw bytes.

    `include_names` is the user's explicit opt-in to shipping real account and channel
    names; it defaults to off, and meta.json records which mode produced the bundle
    either way.

    Table-by-table: a single table's query/serialize failure is caught, logged, and
    recorded in errors.json inside the bundle rather than aborting the whole export. Only
    if every single piece fails does this raise, so the route can return a proper JSON
    error instead of a silently empty zip.
    """
    from .config import load_config

    buf = BytesIO()
    errors = {}
    wrote_anything = False
    # Shared by every table that names a path, so meta.json's disclosure covers the whole
    # export and one unreachable mount trips the breaker once rather than per table.
    statter = _PathStatter()

    # Built before anything is written: every _write_* call sanitizes through it, so it
    # has to know the account names before the first file lands in the zip.
    #
    # This one failure is deliberately fatal rather than per-table, unlike everything
    # below. Without the account list there is no way to sweep account names out of
    # alert bodies, event details and the log tail, so degrading here would not produce
    # a bundle missing one file - it would produce a bundle that leaks the exact strings
    # this pass exists to remove, while still looking complete. Failing closed is the
    # right direction when the two trade off.
    account_rows = _accounts_or_refuse()
    # Read before the sanitizer, since a former login's name is read back from its lines.
    # Losing it costs only dvr.log, as it always has.
    log_tail = log_tail_error = None
    try:
        log_tail = _build_log_tail()
    except Exception as exc:
        log.error('Support bundle: dvr.log failed: %s', exc)
        log_tail_error = exc
    sanitizer = _sanitizer_or_refuse(account_rows, include_names, load_config(), log_tail)

    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:

        def _put(filename, text):
            nonlocal wrote_anything
            zf.writestr(filename, text)
            wrote_anything = True

        def _write_text(filename, text):
            """Free-form text (dvr.log). Its newlines are real characters, so they
            terminate a URL run on their own and sanitizing the whole blob is correct."""
            _put(filename, sanitizer.text(text))

        def _write_json(filename, obj):
            """Structured data: sanitize per value (_redact_deep), then serialize.

            The second sweep over the serialized text is belt-and-braces, not the
            mechanism - _redact_deep has already covered every string, and re-running
            over its output is a no-op: redact_urls_in_text emits
            '<scheme>://[url redacted]' and '[' is outside the URL character class so
            nothing it produced can match again (dev/changelog/837). It runs only the
            sweeps that cannot match a pseudonym, a key or a number (`serialized=True`):
            a name or a username matched across serialized JSON could rewrite any of
            them (dev/changelog/2061). It can therefore only fire on a value the deep
            walk missed, where over-redacting beats shipping the value.
            """
            text = json.dumps(
                _redact_deep(obj, sanitizer), indent=2,
                default=lambda o: _redacted_default(o, sanitizer))
            _put(filename, sanitizer.text(text, serialized=True))

        try:
            _write_json('config.yaml', mask_config(load_config()))
        except Exception as exc:
            log.error('Support bundle: config.yaml failed: %s', exc)
            errors['config.yaml'] = str(exc)

        if log_tail_error is not None:
            errors['dvr.log'] = str(log_tail_error)
        else:
            try:
                _write_text('dvr.log', log_tail)
            except Exception as exc:
                log.error('Support bundle: dvr.log failed: %s', exc)
                errors['dvr.log'] = str(exc)

        try:
            accounts = [_account_to_dict(a, sanitizer) for a in Account.query.all()]
            _write_json('accounts.json', accounts)
        except Exception as exc:
            log.error('Support bundle: accounts.json failed: %s', exc)
            errors['accounts.json'] = str(exc)

        # Before channels.json, not after: the channels named by the events that actually
        # ship are part of what channels.json has to cover, and the cap means that set is
        # only knowable from the written rows. Zip entry order carries no meaning.
        event_channel_ids = set()
        try:
            total_events, event_rows = _channel_event_rows()
            event_channel_ids = {e.channel_id for e in event_rows if e.channel_id}
            _write_json('channel_events.json', {
                'note': _CHANNEL_EVENTS_NOTE,
                'total_event_count': total_events,
                'included_event_count': len(event_rows),
                'events': [_row_to_dict(e) for e in event_rows],
            })
        except Exception as exc:
            log.error('Support bundle: channel_events.json failed: %s', exc)
            errors['channel_events.json'] = str(exc)

        try:
            implicated = _implicated_channel_ids() | event_channel_ids
            rows = (Channel.query.filter(Channel.id.in_(implicated)).all()
                    if implicated else [])
            categories, epg_ids = _channel_pseudonyms(rows)
            payload = {
                'note': _CHANNELS_NOTE,
                'included_because': _CHANNELS_INCLUSION_RULE,
                'included_channel_count': len(rows),
                'channels': [_channel_to_dict(c, sanitizer, categories, epg_ids)
                             for c in rows],
            }
            # Nested rather than folded into the outer guard: the aggregate is a whole-
            # table scan and the individually-shipped rows are the part a reader actually
            # follows, so losing the former must not cost the latter.
            try:
                total, aggregate = _channel_aggregate()
                payload['total_channel_count'] = total
                payload['aggregate'] = aggregate
            except Exception as exc:
                log.error('Support bundle: channels.json aggregate failed: %s', exc)
                errors['channels.json:aggregate'] = str(exc)
                payload['aggregate_error'] = (
                    'The per-shape channel counts could not be built; the channels listed '
                    'above are the implicated ones only and are not the whole table.')
            _write_json('channels.json', payload)
        except Exception as exc:
            log.error('Support bundle: channels.json failed: %s', exc)
            errors['channels.json'] = str(exc)

        try:
            groups = [_group_to_dict(g, sanitizer) for g in ChannelGroup.query.all()]
            _write_json('channel_groups.json', groups)
        except Exception as exc:
            log.error('Support bundle: channel_groups.json failed: %s', exc)
            errors['channel_groups.json'] = str(exc)

        for model, filename in _FULL_ROW_TABLES:
            try:
                path_fields = _PATH_FIELDS.get(model, ())
                rows = []
                for row in model.query.all():
                    out = _row_to_dict(row)
                    for field in path_fields:
                        out[f'{field}_stat'] = statter.stat(out.get(field))
                    rows.append(out)
                _write_json(filename, rows)
            except Exception as exc:
                log.error('Support bundle: %s failed: %s', filename, exc)
                errors[filename] = str(exc)

        # The Readiness page's own Copy report text, not a second rendering of the checks:
        # report_text() is the one writer, so a new or reworded check reaches the bundle
        # with no edit here. Group names are not swept from free text (_group_to_dict), so
        # the checks name groups and accounts by id themselves in this mode. On-demand
        # checks read as whatever this process last ran - building a bundle never logs in
        # to a provider or sends a message (dev/changelog/1010).
        try:
            from .readiness import evaluate
            _write_text('readiness.txt',
                        evaluate(pseudonymize=not include_names)['report'])
        except Exception as exc:
            log.error('Support bundle: readiness.txt failed: %s', exc)
            errors['readiness.txt'] = str(exc)

        try:
            _write_json('apscheduler_jobs.json', _apscheduler_jobs())
        except Exception as exc:
            log.error('Support bundle: apscheduler_jobs.json failed: %s', exc)
            errors['apscheduler_jobs.json'] = str(exc)

        # The output feed's own lines (DESIGN-output-feed.md section 8): its settings minus
        # the credentials, who is watching now and the last session ends by reason - ids
        # only, so no channel or account name rides along.
        try:
            from .output_feed import bundle_facts
            _write_json('output_feed.json', bundle_facts(load_config()))
        except Exception as exc:
            log.error('Support bundle: output_feed.json failed: %s', exc)
            errors['output_feed.json'] = str(exc)

        # The player API's own lines (DESIGN-output-feed.md section 12): its switches, how
        # many TVs are paired, on and listening, and how many run each app build. Counts and
        # version strings only: no TV's name, address or login.
        try:
            from .player_api import facts as player_api_facts
            _write_json('player_api.json', player_api_facts(load_config()))
        except Exception as exc:
            log.error('Support bundle: player_api.json failed: %s', exc)
            errors['player_api.json'] = str(exc)

        # Last, not first: its redaction disclosure reports how many account-name
        # occurrences were swept out of free text, and its filesystem_check reports what
        # the stat pass managed - neither is final until every other file has been built.
        # Zip entry order carries no meaning.
        try:
            _write_json('meta.json', _build_meta(sanitizer, statter))
        except Exception as exc:
            log.error('Support bundle: meta.json failed: %s', exc)
            errors['meta.json'] = str(exc)

        if errors:
            try:
                _write_json('errors.json', errors)
            except Exception as exc:
                log.error('Support bundle: errors.json itself failed: %s', exc)

    if not wrote_anything:
        raise RuntimeError('Support bundle export failed entirely: ' + json.dumps(errors))

    return buf.getvalue()
