"""What the IPTV Output page shows (templates/iptv_output.html, mockup 53, dev/changelog/1526).

One function, page_context(), and a fixed number of queries whatever the guide holds: the
catalog's own, the accounts, the sports channels' games, the listings on now for the channels
being watched, one page of Recent plays with its counts, and which version of the address
notice was hidden. Nothing here writes; the page's actions are app/routes/iptv_output.py.

No password reaches this module's output. The Connect card shows a login's through that login's
own reveal route, and the two playlist addresses are handed over as templates with PASSWORD_SLOT
where the password goes, so the page source holds no secret.
"""
import json
import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import quote, urlsplit

from flask import current_app, url_for

from . import connection_limits as connlim
from . import output_feed, pip_channels, pip_engine, player_api, player_app, player_messages, proxy_trust, public_listener
from . import db
from .channel_avoids import SET_KEEP_OPTIONS
from .config import MASK_SENTINEL, PROXY_FIX_ARGS, changed_from_default, public_url
from .health_bands import failing_threshold
from .database import (GUEST_MOVE_CHOOSE, GUEST_MOVE_OFF, GUEST_MOVE_SET, FEED_PICTURE_BACK, FEED_PICTURE_CARD, FEED_PICTURE_STOPPED, FEED_PLAY_ENDED, FEED_PLAY_PICTURE, FEED_PLAY_REDIRECTED, FEED_PLAY_REFUSED, Account, Recording,
                       EPGEntry, OutputFeedLogin, OutputFeedPlay, OutputFeedPlayStretch, PipChannel, UserPref)
from .auth import lockout_words, steps_words
from .fmt_utils import counted, fmt_bytes, fmt_duration, initials, join_labels, length_words
from .tz_utils import ago, day_label, format_local, get_display_tz, is_24h

log = logging.getLogger(__name__)

STATE_ON = 'on'
STATE_OFF = 'off'
STATE_SETUP = 'setup'       # no login at all yet, so nothing can be turned on

ADDRESS_SET = 'set'
ADDRESS_UNSET = 'unset'
ADDRESS_LOCALHOST = 'localhost'   # unset, and the page was opened on an address only this computer has

#: Where the password goes in a playlist address the page is handed.
PASSWORD_SLOT = '{password}'
#: Lines of Recent plays to a page.
PLAYS_PER_PAGE = 10

#: The user pref holding which version of the "ChannelBin's address is not set" notice was
#: hidden. A version, not a yes/no, so a release that changes what the notice says raises
#: ADDRESS_NOTICE_VERSION and shows it once more (the group-create intro's pattern,
#: dev/changelog/831). The page is handed both, so this is the one spelling of each.
ADDRESS_NOTICE_PREF = 'iptv_address_notice_hidden_version'
ADDRESS_NOTICE_VERSION = 1

PROXY_UNSEEN = 'unseen'       # a reverse proxy's headers arrive and flask.behind_proxy is off
PROXY_RESTART = 'restart'     # it was turned on and waits for a restart
PROXY_UNLISTED = 'unlisted'   # it is on, and the proxy is not in flask.trusted_proxies
#: Whose word the public port takes for a player's address (_public_proxy).
PUBLIC_PROXY_OFF = 'off'        # nobody's: every player is the proxy's address
PUBLIC_PROXY_ANY = 'any'        # any caller that sends a proxy's headers
PUBLIC_PROXY_LISTED = 'listed'  # only a peer in flask.trusted_proxies
#: The headers a reverse proxy adds to what it passes on.
_PROXY_HEADERS = ('X-Forwarded-For', 'X-Forwarded-Proto', 'X-Forwarded-Host', 'X-Real-IP',
                  'Forwarded')
#: What the Settings page's proxy check plants in X-Forwarded-For: a documentation address
#: (RFC 5737) no visitor can really have, so finding it again says what the proxy did with it.
PROXY_PROBE_ADDRESS = '203.0.113.7'
PROBE_APPENDED = 'appended'   # the proxy added the visitor after the planted value
PROBE_REPLACED = 'replaced'   # the proxy wrote its own value over it
PROBE_PASSED = 'passed'       # the planted value came through as the last one: the proxy passed it on
PROBE_DROPPED = 'dropped'     # no X-Forwarded-For at all: the proxy removed it and sends none
PLAYS_ALL = 'all'

#: What the IPTV Output page's mode setting says under each choice.
MODE_HELP = {
    output_feed.MODE_PROXY: ('ChannelBin plays the channel through itself. It can move a merged channel to another '
                             'channel mid-stream and say why a play stopped.'),
    output_feed.MODE_MIXED: ('Merged channels and sports channels play through ChannelBin, so a merged channel can '
                             'move to another channel mid-stream and a sports channel\'s waiting screen '
                             'turns into the game by itself. Every other channel is sent straight to your '
                             'IPTV provider\'s own stream, which ChannelBin never sees end. An Up next channel '
                             'is ChannelBin\'s own picture and plays through it in every mode.'),
    output_feed.MODE_REDIRECT: ('The IPTV player is sent to your IPTV provider\'s own stream. No move to '
                                'another channel, your provider\'s login reaches the player, and '
                                'ChannelBin never sees the play end.'),
}

#: The mode choice as the IPTV Output page and Settings offer it, in the order shown.
MODE_LABELS = [(output_feed.MODE_PROXY, 'Proxy, everything through ChannelBin'),
               (output_feed.MODE_MIXED, 'Mixed, merged channels and sports channels through ChannelBin'),
               (output_feed.MODE_REDIRECT, 'Redirect, everything straight from the provider')]

KIND_TEXT = {output_feed.KIND_CHANNEL: 'Channel', output_feed.KIND_GROUP: 'Merged channel',
             output_feed.KIND_SPORTS: 'Sports channel', output_feed.KIND_UP_NEXT: 'Up next channel',
             output_feed.KIND_PIP: 'Picture-in-picture channel', output_feed.KIND_DYNAMIC: 'Channel',
             output_feed.KIND_DYNAMIC_GROUP: 'Merged channel', output_feed.KIND_LISTED: 'Channel',
             output_feed.KIND_LISTED_GROUP: 'Merged channel'}
_PLAY_CHIPS = {FEED_PLAY_ENDED: 'Ended', FEED_PLAY_REFUSED: 'Refused',
               FEED_PLAY_REDIRECTED: 'Tuned in', FEED_PLAY_PICTURE: 'Small picture'}

#: The page's tabs (design/standard.md 3.2), each its own address (?tab=). Channels is a page of
#: its own (/iptv-output/arrange), so it is a link in the strip and not one of these.
TAB_OVERVIEW = 'overview'
TAB_LOGINS = 'logins'
TAB_PIP = 'pip'
TAB_ACTIVITY = 'activity'
TAB_SETTINGS = 'settings'
TABS = (TAB_OVERVIEW, TAB_LOGINS, TAB_PIP, TAB_ACTIVITY, TAB_SETTINGS)
#: The Overview tab's cards, each in its home column on a desktop (design/standard.md 4.4).
#: In this order on a phone, where Watching now comes before Recent plays (design/standard.md 3.4).
LAYOUT_COLS = {'stats': 'top', 'watching': 'side', 'plays': 'main', 'logins': 'side', 'tvs': 'side',
               'accounts': 'side'}
LAYOUT_NAMES = {'stats': 'Big numbers', 'plays': 'Recent plays', 'watching': 'Watching now',
                'logins': 'Logins', 'tvs': 'TVs', 'accounts': 'Accounts it plays from'}
LAYOUT_PREF_KEY = 'iptv_output_layout'
#: Which view of the Settings tab is open, kept for this page alone (design/standard.md 4.14).
SETTINGS_VIEW_PREF = 'iptv_output_settings_view'
#: How many plays the Overview's Recent plays shows; the Activity tab has every one.
LATEST_PLAYS = 5
_OWN_LOGO = '/static/' + output_feed.OWN_LOGO_FILE


def page_logo(row, name: str = '') -> dict:
    """The logo tile a row of this page leads with (design/standard.md 4.22): the channel's own
    logo through /api/channels/<id>/logo, ChannelBin's for its own channels, a league's
    downloaded badge for a sports channel that has one, else the name's initials."""
    label = name or (row.name if row is not None else '')
    if row is None:
        return {'logo_url': '', 'initials': initials(label)}
    if row.kind == output_feed.KIND_SPORTS and row.logo_file:
        return {'logo_url': url_for('sports.league_badge', name=row.logo_file), 'initials': initials(label)}
    if row.kind in (output_feed.KIND_UP_NEXT, output_feed.KIND_SPORTS, output_feed.KIND_PIP):
        return {'logo_url': _OWN_LOGO, 'initials': initials(label)}
    if row.kind in output_feed.SINGLE_KINDS + output_feed.MERGED_KINDS:
        return {'logo_url': (url_for('channels.channel_logo', channel_id=row.logo_channel_id)
                             if row.logo_channel_id is not None else ''),
                'initials': initials(label)}
    raise ValueError(f'Unknown feed row kind "{row.kind}"')
#: Why a channel in a category of the owner's own has no switch outside that category's page.
_LISTED_TIP = ('This place of it is in a category you made, and has its own switch on the category\'s page.')


#: What the Logins card says about the public port (_public()), one per case, each drawn by its
#: own branch in templates/iptv_output.html.
PUBLIC_OPEN = 'open'
PUBLIC_OPEN_NO_URL = 'open-no-url'
PUBLIC_FAILED = 'failed'
PUBLIC_WAITING = 'waiting'
PUBLIC_UNSET = 'unset'
#: A public port is set, but the IPTV output is not switched to answer on it.
PUBLIC_NOT_SWITCHED = 'not-switched'
#: The IPTV output is switched to answer on the public port, but no port is set.
PUBLIC_NO_PORT = 'no-port'
#: Added to the mode's help in mixed and redirect mode: who the mode sends to the provider
#: (output_feed.relays_for, dev/changelog/1781).
LOGIN_MODE_NOTE = (' Only a login you let play straight from your provider, with Change in its row, '
                   'is ever sent there. Every other login plays through ChannelBin.')
#: Added to the mode's help when the public port is open and the mode is not proxy.
PUBLIC_MODE_NOTE = (' A play on the public port always goes through ChannelBin, whatever this says, '
                    'so your IPTV provider\'s login never reaches a player outside your home network.')
_LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})


def feed_state(fcfg: dict, has_login: bool) -> str:
    if not has_login:
        return STATE_SETUP
    return STATE_ON if output_feed.is_enabled(fcfg) else STATE_OFF


def _times(n: int) -> str:
    return 'once' if n == 1 else f'{n} times'


def address(cfg: dict, host_url: str) -> dict:
    """Where a connect detail points: ChannelBin's address from Settings when set, else the
    address the page was opened on, and which of the three that is (ADDRESS_*)."""
    stored = public_url(cfg)
    base = stored or host_url.rstrip('/')
    if stored:
        state = ADDRESS_SET
    elif (urlsplit(base).hostname or '') in _LOCAL_HOSTS:
        state = ADDRESS_LOCALHOST
    else:
        state = ADDRESS_UNSET
    return {'state': state, 'base': base}


def proxy_state(cfg: dict, headers, wired: bool, trusted: bool) -> str:
    """'' when ChannelBin sees this page's visitor as they are, else why it does not. The page
    is on the web UI's port, so this is about that port only. `headers` are the page request's
    own, `wired` is whether this process believes a proxy on the web UI's port
    (proxy_trust.wired(app).web) and `trusted` whether this request's headers were believed
    (proxy_trust.is_trusted). With a proxy in front and not believed, every request looks like
    the proxy's: http where the visitor typed https, and the proxy's address for every IPTV
    player. The headers are only looked for here, never believed."""
    if trusted or not any(headers.get(name) for name in _PROXY_HEADERS):
        return ''
    if wired:
        return PROXY_UNLISTED
    return PROXY_RESTART if (cfg.get('flask') or {}).get('behind_proxy') else PROXY_UNSEEN


def _forwarded_for(value) -> list:
    return [part.strip() for part in str(value or '').split(',') if part.strip()]


def proxy_check(environ, probe: bool) -> dict:
    """What a request arrived with and what believing its proxy would make of it, for the
    Settings page's proxy check, which is a check of the web UI's port. Only the proxy headers are reported, never any other.

    Read from the request as it arrived: with the setting already on, ProxyFix has rewritten
    the environ and kept the originals under 'werkzeug.proxy_fix.orig', which are put back
    before ProxyFix is run once more over a copy. Nothing here is applied to the request.

    `probe` says the browser planted PROXY_PROBE_ADDRESS in X-Forwarded-For, and the answer
    says what the proxy did with it: added the visitor after it (appended), wrote over it
    (replaced), passed it on as the last value (passed), which is what lets a caller pick its
    own address past the login lockout, or sent no X-Forwarded-For at all (dropped), which
    leaves every visitor looking like the proxy even with the setting on. A request with no proxy in front also reads as
    passed, so the page asks without the probe first and believes the probe only when that
    first answer saw a proxy."""
    from werkzeug.middleware.proxy_fix import ProxyFix
    from werkzeug.wrappers import Request

    arrived = dict(environ)
    arrived.update(environ.get('werkzeug.proxy_fix.orig') or {})
    arrived.pop('werkzeug.proxy_fix.orig', None)
    headers = Request(arrived).headers
    found = {name: headers.get(name) for name in _PROXY_HEADERS if headers.get(name)}
    seen = {}
    ProxyFix(lambda env, start: seen.update(env) or [], **PROXY_FIX_ARGS)(dict(arrived), None)
    direct, would = Request(arrived), Request(seen)
    chain = _forwarded_for(found.get('X-Forwarded-For'))
    if not probe:
        planted = ''
    elif not chain:
        planted = PROBE_DROPPED
    elif PROXY_PROBE_ADDRESS not in chain:
        planted = PROBE_REPLACED
    elif chain[-1] == PROXY_PROBE_ADDRESS:
        planted = PROBE_PASSED
    else:
        planted = PROBE_APPENDED
    return {
        'proxied': bool(found), 'headers': found, 'forwarded_for': chain,
        'direct': {'client': direct.remote_addr, 'origin': f'{direct.scheme}://{direct.host}'},
        'would': {'client': would.remote_addr, 'origin': f'{would.scheme}://{would.host}'},
        'probe': planted,
    }


def address_notice_hidden() -> bool:
    """Whether this version of the address notice was hidden."""
    pref = db.session.get(UserPref, ADDRESS_NOTICE_PREF)
    try:
        stored = int(json.loads(pref.value)) if pref and pref.value else 0
    except (TypeError, ValueError, OverflowError):
        log.warning('Stored %s %r is not a version number - showing the notice.',
                    ADDRESS_NOTICE_PREF, pref.value)
        stored = 0
    return stored >= ADDRESS_NOTICE_VERSION


def _connect(logins: list, base: str) -> dict:
    """The Connect card: the server address, and for each login (`logins`, _logins()'s views) its
    username and its two playlist addresses with PASSWORD_SLOT for the password. The card shows one
    login at a time, picked at its top (dev/changelog/1781)."""
    out = []
    for login in logins:
        query = f'username={quote(login["username"], safe="")}&password={PASSWORD_SLOT}'
        out.append({'id': login['id'], 'name': login['name'], 'username': login['username'],
                    'on': login['on'],
                    'm3u': f'{base}/get.php?{query}&type=m3u_plus',
                    'xmltv': f'{base}/xmltv.php?{query}'})
    return {'server': base, 'logins': out}


_NO_SPORTS = (None, None, None, None)


def _sports_programs(rows, now: datetime, days: int, after, blocked=frozenset(), allowed=None) -> tuple:
    """({sports row id: (the game on now, the last one that ended no more than `after` ago, the
    next one, the first one started early with Start broadcast), each or None}, {event id: [names of the
    sports channels carrying it]}), from guide_programs' two queries. Never playing_now() per row.
    `blocked` and `allowed` are the account ids a play drops, so a game's description counts the
    channels a tune-in could really use, as the guide the feed sends does."""
    from . import sports_feed
    sports = [r for r in rows if r.kind == output_feed.KIND_SPORTS]
    names = {r.row.row.id: r.name for r in sports}
    out, carrying = {}, {}
    for program in sports_feed.guide_programs([r.row for r in sports], now - after, days,
                                               blocked=blocked, allowed=allowed, asked_at=now):
        on_now, ended, following, opened = out.get(program.row_id, _NO_SPORTS)
        if program.event is not None:
            carrying.setdefault(program.event.id, []).append(names[program.row_id])
            if opened is None and sports_feed.live_now_on(program.event, now):
                opened = program
        if program.start <= now < program.stop:
            on_now = on_now or program
        elif program.stop <= now:
            ended = program     # ordered by start, so the last one wins
        elif following is None:
            following = program
        out[program.row_id] = (on_now, ended, following, opened)
    return out, carrying


def _sports_tuned(entry: tuple, now: datetime, window: tuple) -> tuple:
    """(program, phase) a tune-in to a sports channel plays now by its guide's times, the same
    order sports_feed.playing_now() takes listings in: a game started early with Start broadcast, then on
    now, then a game that may be running long, then the next game's early start; a game outside
    its own time counts only when a guide lists it or a channel's name gives it (Program.playable),
    since playing_now() has nothing to play otherwise, and runs long only when a guide lists it,
    since a game taken from a name ends at its pick's end. (None, '') when the channel has nothing
    near. The guide's times stand in for the
    listings' here, so this is what the row says, not a play."""
    from .sports_feed import PHASE_AFTER, PHASE_BEFORE, PHASE_LIVE_NOW, PHASE_ON
    before, after = window
    on_now, ended, following, opened = entry
    if opened is not None and opened.playable:
        # Opened early, it holds the channel; once its time comes it reads as any game does, as
        # the play's own label does (playing_now relabels only the time before its listing).
        if now < opened.start:
            return opened, PHASE_LIVE_NOW
        return opened, PHASE_ON if now < opened.stop else PHASE_AFTER
    if on_now is not None:
        return on_now, PHASE_ON
    if ended is not None and ended.listed and now < ended.stop + after:
        return ended, PHASE_AFTER
    if following is not None and following.playable and following.start - before <= now:
        return following, PHASE_BEFORE
    return None, ''


def channel_url_maker():
    """A function giving a channel's page address from its id, for a page that names thousands of
    channels: the route is built once and the id put into it after. url_for() per row measured
    33 microseconds a call, 0.8 s of a dynamic category's page at 5,000 channels and five links
    a row (dev/changelog/1870). The address is the route's own, never spelled here."""
    probe = 987654321987
    head, _, tail = url_for('channels.channel_detail', channel_id=probe).partition(str(probe))
    return lambda channel_id: f'{head}{channel_id}{tail}'


def _row_view(row, accounts: dict, blocked, allowed, sports: dict, watching: dict, now, tz,
              h24, window: tuple, fcfg: dict, described: dict, channel_url=None) -> dict:
    """One feed row as the Channels card shows it. `state` is exactly one of on / hidden /
    left_out; `problem` says why a play would not start, and is set on a left-out row too.
    `how` is how a play of it is delivered, said only in mixed mode, where rows differ."""
    view = {'feed_id': row.feed_id, 'kind': row.kind, 'kind_text': KIND_TEXT[row.kind],
            'name': row.name, 'category': row.category, 'num': row.num or '-',
            # The name a player is sent when the owner gave it another (DESIGN-output-feed.md
            # 16.7): the page names the row by its real name and says this under it.
            'sent_as': row.sent_name if row.sent_name != row.name else '',
            'is_sports': row.kind == output_feed.KIND_SPORTS,
            'is_up_next': row.kind == output_feed.KIND_UP_NEXT,
            'is_pip': row.kind == output_feed.KIND_PIP, 'pip': None, 'is_league': False,
            'on': row.offered, 'switchable': True, 'switch_tip': '', 'problem': '',
            'plays': None, 'note': '', 'sub': KIND_TEXT[row.kind],
            'watching': watching.get(row.feed_id, 0), 'how': '', 'how_tip': '',
            'category_hidden': row.category_hidden}
    if output_feed.mode_of(fcfg) == output_feed.MODE_MIXED:
        if row.kind == output_feed.KIND_UP_NEXT:
            view['how'] = 'Through ChannelBin'
            view['how_tip'] = ('ChannelBin\'s own picture, so it always plays through ChannelBin and uses no '
                               'connection to your IPTV provider.')
        elif row.kind == output_feed.KIND_PIP:
            view['how'] = 'Through ChannelBin'
            view['how_tip'] = ('ChannelBin makes its picture, so it plays through ChannelBin in every mode.')
        elif output_feed.relays(fcfg, row.feed_id):
            view['how'] = 'Through ChannelBin'
            view['how_tip'] = ('ChannelBin plays it through itself, so it can move to another channel '
                               'when a stream drops, and a sports channel\'s waiting screen turns into '
                               'the game by itself.')
        else:
            view['how'] = 'Straight from your IPTV provider'
            view['how_tip'] = ('The IPTV player is sent to the channel\'s own stream, so ChannelBin '
                               'sees it tune in and never sees it stop.')
    if row.left_out or row.held_state:
        view['state'] = 'left_out'
    elif not row.on_output:
        view['state'] = 'hidden'
    else:
        view['state'] = 'on'

    if channel_url is None:
        channel_url = channel_url_maker()

    def plays_from(channel):
        account = accounts.get(channel.account_id)
        return {'name': channel.name, 'url': channel_url(channel.id), 'account': account}

    if row.kind in output_feed.SINGLE_KINDS:
        view['url'] = channel_url(row.row.id)
        if row.kind == output_feed.KIND_DYNAMIC:
            # Its channel collection put it in its category: its On the output switch is the
            # category's, on the category's own page (DESIGN-collections.md D20).
            view['switchable'] = False
            view['switch_tip'] = ("This channel comes from its category's channel collection. Turn it off "
                                  "on the category's page to keep it from IPTV players.")
        elif row.kind == output_feed.KIND_LISTED:
            view['switchable'], view['switch_tip'] = False, _LISTED_TIP
        # A plain channel is a provider channel: any account that carries it can play it.
        usable = sorted(a for a in row.accounts
                        if a not in blocked and (allowed is None or a in allowed))
        if row.left_out and row.left_out != output_feed.LEFT_OUT_TWICE:
            view['problem'] = ('Not on the output: every account that carries it is switched off '
                               'under Accounts it plays from, on the IPTV Output page\'s Overview.')
            view['switchable'] = False
            view['switch_tip'] = ('Every account that carries it is switched off under Accounts it '
                                  'plays from, on the IPTV Output page\'s Overview. Switch one of '
                                  'them on to put this channel back.')
        elif not usable:
            # The play itself is what refuses this (the seat is never given), so the row
            # says it before a player finds out.
            view['problem'] = ('Nothing to play: its account is blocked right now.' if len(row.accounts) < 2
                               else 'Nothing to play: every account that carries it is blocked right now.')
        elif row.row.account_id in usable:
            # A channel plays from itself, so only its account is worth saying.
            view['plays'] = dict(plays_from(row.row), name='')
        else:
            # Its own account cannot play it, so another account that carries it would.
            view['plays'] = {'name': '', 'url': channel_url(row.row.id), 'account': accounts.get(usable[0])}
    elif row.kind in output_feed.MERGED_KINDS:
        view['url'] = url_for('channel_groups.group_detail', group_id=row.row.id)
        if row.kind == output_feed.KIND_DYNAMIC_GROUP:
            # In its category through its channel collection: its On the output switch is the
            # category's, on the category's own page (DESIGN-collections.md D20).
            view['switchable'] = False
            view['switch_tip'] = ("This merged channel comes from its category's channel collection. Turn it off "
                                  "on the category's page to keep it from IPTV players.")
        elif row.kind == output_feed.KIND_LISTED_GROUP:
            view['switchable'], view['switch_tip'] = False, _LISTED_TIP
        if row.plays is not None:
            view['plays'] = plays_from(row.plays)
            # Counted in channels, as the group's own page counts them: a provider stream
            # once. The rows and their channels are loaded with the group.
            from .channel_groups import stream_count
            view['note'] = (f'The best of {counted(stream_count(row.members), "channel")} it can play right '
                            f'now, of {stream_count(m.channel for m in row.row.memberships)} in the merged channel')
        else:
            view['problem'] = f'Nothing to play: {row.why_none or "no channel in the merged channel can play right now"}.'
    elif row.kind == output_feed.KIND_SPORTS:
        served = row.row
        view['url'] = url_for('sports.league_page', league_id=served.league.id)
        view['sub'] = (f'{KIND_TEXT[row.kind]} - every {served.name} game' if served.is_team
                       else f'{KIND_TEXT[row.kind]} - {served.league.name}')
        # A sports channel's switch is its league's own, and one that is off is not a feed row
        # at all, so this page could never offer to turn it back on.
        view['switchable'] = False
        view['switch_tip'] = 'Turned on and off on its league\'s page in Sports.'
        from . import sports_words
        from .sports_feed import PHASE_AFTER, PHASE_BEFORE, PHASE_LIVE_NOW, PHASE_ON, event_word
        entry = sports.get(served.row.id, _NO_SPORTS)
        tuned, phase = _sports_tuned(entry, now, window)
        following = entry[2]
        view['sports_now'] = tuned.title if tuned is not None else ''
        if phase == PHASE_LIVE_NOW:
            view['sports_when'] = ('playing ahead of its start' if tuned.named is not None
                                   else 'playing ahead of its listing')
            view['note'] = tuned.description
        elif phase == PHASE_ON:
            view['sports_when'] = 'on now'
            view['note'] = tuned.description
        elif phase == PHASE_AFTER:
            view['sports_when'] = (f'listed until {day_label(tuned.stop, now, tz).lower()} '
                                   f'{format_local(tuned.stop, "clock", tz=tz, h24=h24)} and may be running long')
            view['note'] = tuned.description
        elif phase == PHASE_BEFORE:
            view['sports_when'] = (f'starts {day_label(tuned.start, now, tz).lower()} at '
                                   f'{format_local(tuned.start, "clock", tz=tz, h24=h24)}')
            view['note'] = tuned.description
        elif phase == '':
            view['sports_when'] = ''
            view['note'] = (f'Next: {following.title}, {day_label(following.start, now, tz)} at '
                            f'{format_local(following.start, "clock", tz=tz, h24=h24)}'
                            if following is not None else f'No {event_word(served.league)} is waiting for it')
        else:
            raise ValueError(f'Unknown play phase "{phase}"')
        if row.left_out:
            # Not a fault: a tune-in from a player that kept it still plays (dev/changelog/1621).
            view['note'] = (f'Not in the channel list right now: {row.left_out}. It comes back as the same '
                            f'channel when one of its {sports_words.many(event_word(served.league))} is that '
                            f'close. {view["note"]}')
    elif row.kind == output_feed.KIND_UP_NEXT:
        ch = row.row
        view['url'] = (url_for('sports.sports_page') if ch.everything
                       else url_for('sports.league_page', league_id=ch.league.id))
        view['sub'] = (f'{KIND_TEXT[row.kind]} - every league you follow' if ch.everything
                       else f'{KIND_TEXT[row.kind]} - {ch.league.name}')
        view['note'] = ('ChannelBin\'s own picture of the coming games, and of the latest results when '
                        'they are turned on under Settings here, a new page every 10 seconds. It '
                        'uses no connection to your IPTV provider.')
        if row.left_out:
            view['problem'] = f'Not on the output: {row.left_out}.'
            view['switch_tip'] = 'Follow something in its league again in Sports to bring it back.'
    elif row.kind == output_feed.KIND_PIP:
        one = row.row
        view['url'] = '#of-pip'
        view['sub'] = 'Picture in picture, swapped' if one.swapped else 'Picture in picture'
        roles = (pip_channels.ROLE_INSET, pip_channels.ROLE_MAIN) if one.swapped else pip_channels.ROLES
        if pip_channels.is_set(one.row):
            view['pip'] = [_pip_plays(described[(one.row.id, role)], label, accounts)
                           for role, label in zip(roles, ('Big', 'Small'))]
        else:
            view['note'] = 'Nothing set up: a card saying so'
        if one.swapped:
            # It follows its channel's switch and has none of its own (DESIGN-pip-channels.md 4.3).
            view['switchable'] = False
            view['switch_tip'] = ('A swapped copy follows its channel. Turn it off with Swapped copy, under '
                                  'Picture-in-picture channels.')
    else:
        raise ValueError(f'Unknown feed row kind "{row.kind}"')
    if row.category_hidden and row.on_output and not view['problem']:
        # Its own switch is on and nothing is wrong with it: its category is hidden
        # (DESIGN-output-feed.md 16.10), which only the category's own switch undoes. The
        # channel's switch still works, so showing the category sends what it is set to send.
        view['problem'] = f'Not on the output: its category "{row.category}" is hidden from IPTV players.'
    # Preview (dev/changelog/1645): a provider's channel previews as itself; ChannelBin's own channels
    # play as a player gets them, a group whether or not it is on the output. A group or an Up next
    # channel that cannot play says why instead; a sports channel always has its waiting screen.
    if row.kind in output_feed.SINGLE_KINDS:
        view['preview'] = {'channel': row.row.id, 'feed': None, 'why': ''}
    else:
        why = view['problem'] if row.kind in (*output_feed.MERGED_KINDS, output_feed.KIND_UP_NEXT) else ''
        view['preview'] = {'channel': None, 'feed': row.feed_id, 'why': why}
    view['hay'] = ' '.join(x for x in (row.name, view['sent_as'], row.category,
                                        (view['plays'] or {}).get('name', '')) if x).lower()
    return view


def _pip_plays(d, label: str, accounts: dict) -> dict:
    """One picture of a picture-in-picture channel for a "plays from" cell: which window it is
    (`label`), and either the channel a play would start from now with its account, or what the
    picture is and when it is on. A game never names a channel here: which one carries it is
    worked out at the tune-in."""
    view = {'label': label, 'text': '', 'warn': d.gone, 'channel': None, 'account': None}
    if d.member is not None:
        view['channel'] = {'name': d.member.name,
                           'url': url_for('channels.channel_detail', channel_id=d.member.id)}
        view['account'] = accounts.get(d.member.account_id)
    elif d.kind == pip_channels.PIP_SOURCE_GAME or d.gone:
        view['text'] = f'{d.short}: {d.sub[:1].lower()}{d.sub[1:]}' if d.sub else d.title
    elif d.kind == pip_channels.PIP_SOURCE_SEARCH:
        view['text'] = f'no channel is named {d.short} right now' if not d.matches else f'{d.short}: nothing it matches can play right now'
        view['warn'] = True
    elif d.kind in (pip_channels.PIP_SOURCE_CHANNEL, pip_channels.PIP_SOURCE_GROUP):
        view['text'] = f'{d.short} cannot play right now'
        view['warn'] = True
    else:
        raise ValueError(f'Unknown kind of picture "{d.kind}"')
    return view


def pip_boxes() -> dict:
    """Where the small picture sits in the stand-in picture, as a CSS box in percent of the
    frame, for every layout a channel can store: 'side', and each corner with each size
    ('brm'). From proc_utils.pip_geometry(), so the stand-in is the real arrangement."""
    from .proc_utils import (PIP_CORNER_SIZES, PIP_CORNERS, PIP_LAYOUT_CORNER, PIP_LAYOUT_SIDE,
                             REENCODE_HEIGHT, REENCODE_WIDTH, pip_geometry)

    def box(g):
        w, h = g.small_w + 2 * g.border, g.small_h + 2 * g.border
        return (f'left:{100 * g.small_x / REENCODE_WIDTH:.2f}%;top:{100 * g.small_y / REENCODE_HEIGHT:.2f}%;'
                f'width:{100 * w / REENCODE_WIDTH:.2f}%;height:{100 * h / REENCODE_HEIGHT:.2f}%')
    side = pip_geometry(PIP_LAYOUT_SIDE)
    out = {'side': box(side),
           'side_main': (f'left:0;top:{100 * side.big_y / REENCODE_HEIGHT:.2f}%;'
                         f'width:{100 * side.big_w / REENCODE_WIDTH:.2f}%;height:{100 * side.big_h / REENCODE_HEIGHT:.2f}%')}
    for corner in PIP_CORNERS:
        for size in PIP_CORNER_SIZES:
            out[corner + size] = box(pip_geometry(PIP_LAYOUT_CORNER, corner, size))
    return out


def _pip_card(rows, described: dict, watching: dict) -> list:
    """The Picture-in-picture card's rows, one per channel a person made, from the catalog's
    rows and describe()'s answers: no query."""
    by_row = {}
    for row in rows:
        if row.kind == output_feed.KIND_PIP:
            by_row.setdefault(row.row.row.id, []).append(row)
    out = []
    boxes = pip_boxes()
    for row_id, feed_rows in by_row.items():
        main = next(r for r in feed_rows if not r.row.swapped)
        twin = next((r for r in feed_rows if r.row.swapped), None)
        row = main.row.row
        is_set = pip_channels.is_set(row)
        pics = {role: described.get((row.id, role)) for role in pip_channels.ROLES}
        games = [d for d in pics.values() if d is not None and d.kind == pip_channels.PIP_SOURCE_GAME]
        sub = f'{pip_channels.layout_words(row)}.' if is_set else pip_channels.NOTHING_SET_UP
        if is_set and len(games) == 2 and all(d.over for d in games):
            sub += ' Its games are over, and it shows that until you change it.'
        if not row.on_output:
            sub += ' Hidden from the IPTV output.'
        spec = {'id': row.id, 'name': row.name, 'layout': row.layout, 'corner': row.corner,
                'size': row.size, 'swapped_copy': bool(row.swapped_copy),
                'main': None, 'inset': None}
        for role in pip_channels.ROLES:
            source, d = pip_channels.source_of(row, role), pics[role]
            if source is not None:
                spec[role] = dict(source.to_dict(), title=d.title, short=d.short, sub=d.sub)
        out.append({
            'id': row.id, 'name': row.name, 'feed_id': main.feed_id, 'num': main.num or '-',
            'twin_num': (twin.num or '-') if twin is not None else '', 'twin_name': pip_channels.swapped_name(row.name),
            'set': is_set, 'on': bool(row.on_output), 'swapped_copy': bool(row.swapped_copy), 'sub': sub,
            'big': pics[pip_channels.ROLE_MAIN], 'small': pics[pip_channels.ROLE_INSET],
            'side': row.layout == pip_channels.PIP_LAYOUT_SIDE,
            'inset_box': boxes['side'] if row.layout == pip_channels.PIP_LAYOUT_SIDE else boxes[row.corner + row.size],
            'main_box': boxes['side_main'] if row.layout == pip_channels.PIP_LAYOUT_SIDE else '',
            'watching': watching.get(main.feed_id, 0) + (watching.get(twin.feed_id, 0) if twin else 0),
            'spec': spec,
        })
    return out


def _pip_live(session, accounts: dict):
    """A combined play's two pictures for Watching now: each the channel and account it plays
    from, or why it is not playing. None for a play that is not on its two pictures."""
    from . import pip_engine
    both = pip_engine.views(session)
    if both is None:
        return None
    out = []
    for label, one in (('Big', both['big']), ('Small', both['small'])):
        text = one['text']
        out.append({'label': label, 'warn': not one['live'],
                    'channel': ({'name': one['channel_name'],
                                 'url': url_for('channels.channel_detail', channel_id=one['channel_id'])}
                                if one['live'] else None),
                    'account': accounts.get(one['account_id']),
                    'text': f'{text[:1].upper()}{text[1:]}' if text else 'Not playing'})
    return out


def _program_times(start, stop, tz, h24) -> str:
    if start is None or stop is None:
        return ''
    return f'{format_local(start, "clock", tz=tz, h24=h24)} - {format_local(stop, "clock", tz=tz, h24=h24)}'


def _stretch_view(leg, accounts: dict, tz, h24, live: bool = False) -> dict:
    """One stretch of a play as Watching now and Recent plays draw it (dev/changelog/2017): a live
    play's output_feed.PlayStretch or a stored OutputFeedPlayStretch, which carry the same names.
    The channel links while its id is kept (a deleted channel's is cleared), the account while it
    exists; the login is its name and the host `name[:port]`, as the account page shows them."""
    skipped = leg.skipped
    if isinstance(skipped, str):
        try:
            skipped = json.loads(skipped)
        except ValueError:
            log.warning('Output feed: stretch %s has unreadable passed-over channels', getattr(leg, 'id', '?'))
            skipped = []
    return {'channel': {'name': leg.channel_name or '-',
                        'url': (url_for('channels.channel_detail', channel_id=leg.channel_id)
                                if leg.channel_id is not None else '')},
            'account': accounts.get(leg.account_id) if leg.account_id is not None else None,
            'login': leg.login_name or '', 'host': leg.host or '',
            'at': format_local(leg.started_at, 'clock', tz=tz, h24=h24) if leg.started_at else '',
            'for': fmt_duration(leg.seconds or 0),
            'left': '' if live else output_feed.stretch_left_text(leg.left_reason),
            # Read from a recording's file, so it used no connection of the account it names.
            'rode': getattr(leg, 'rode_recording_id', None) is not None,
            'live': live, 'program': leg.program or '',
            'program_times': _program_times(leg.program_start, leg.program_stop, tz, h24),
            'skipped': [{'name': x.get('name') or '', 'why': x.get('why') or ''} for x in (skipped or [])]}


def _watching(sessions, by_feed: dict, accounts: dict, sports: dict, now, tz, h24, window: tuple,
              described: dict) -> list:
    """The live plays, each with what the channel it plays from lists now, else what its row's
    guide lists: ONE listings query for every watched channel together. Each carries its chain of
    stretches (output_feed.stretches_now()), whose newest names the login and host it streams
    from, all from memory."""
    from . import db
    # A guide is the provider channel's (dev/changelog/2039): `programs` is keyed on one, and
    # a play's own channel row is looked up through `stream_of`.
    from .provider_channels import of_rows
    stream_of = of_rows(s.channel_id for s in sessions if s.channel_id is not None)
    listing_ids = {by_feed[s.feed_id].listings_provider_channel_id for s in sessions
                   if s.feed_id in by_feed and by_feed[s.feed_id].listings_provider_channel_id}
    listing_ids |= set(stream_of.values())
    programs = {}
    if listing_ids:
        found = (db.session.query(EPGEntry.provider_channel_id, EPGEntry.title, EPGEntry.start_time,
                                  EPGEntry.stop_time)
                 .filter(EPGEntry.provider_channel_id.in_(list(listing_ids)),
                         EPGEntry.start_time <= now, EPGEntry.stop_time > now)
                 .order_by(EPGEntry.start_time).all())
        for pc_id, title, start, stop in found:
            programs[pc_id] = (title, start, stop)   # the latest start wins an overlap
    out = []
    for s in sorted(sessions, key=lambda x: x.started_at):
        row = by_feed.get(s.feed_id)
        d = s.to_dict()
        legs = output_feed.stretches_now(s)
        ride = output_feed.ride_of(s)
        playing = s.state in (output_feed.STATE_STARTING, output_feed.STATE_STREAMING)
        # The stretch open now, when the play is on a channel: its login and host.
        current = legs[-1] if legs and playing and legs[-1].channel_id == s.channel_id else None
        view = {'id': s.id, 'client': s.client, 'login': s.feed_login, 'name': row.name if row else s.label,
                # A paired TV's name, shown where an IPTV player's address is, and what the TV
                # says it is drawing (app/player_api.py, dev/changelog/2292).
                'device': s.device_name, 'tv_line': player_api.readings_line(s) if s.device_id is not None else '',
                'ask_line': _ask_line(s),
                'kind_text': KIND_TEXT[row.kind] if row else '', 'row_url': '',
                'channel_id': s.channel_id, 'channel_name': s.channel_name,
                'channel_url': (url_for('channels.channel_detail', channel_id=s.channel_id)
                                if s.channel_id is not None else ''),
                # A play read from a recording is on no account's connection: the recording is
                # named in its place (DESIGN-shared-connection.md 12).
                'account': accounts.get(s.account_id) if ride is None else None,
                'ride': _ride_view(ride) if ride is not None else None,
                'starting': s.state == output_feed.STATE_STARTING,
                'waiting': s.state == output_feed.STATE_WAITING,
                'showing': s.state == output_feed.STATE_SHOWING,
                'on_card': s.state == output_feed.STATE_CARD,
                'card_text': f'{s.card_text[:1].upper()}{s.card_text[1:]}' if s.card_text else '',
                'pip': None, 'pip_live': None, 'combine_off': '',
                'waiting_text': _waiting_text(s),
                'from_screen': ('' if s.left_screen_at is None
                                else f'Came from its card after {fmt_duration(s.screen_seconds)}'
                                if s.pip_row_id is not None
                                else f'Came from the waiting screen after {fmt_duration(s.screen_seconds)}'),
                'elapsed': fmt_duration(d['elapsed_seconds']),
                'sent': fmt_bytes(s.bytes_sent) if s.bytes_sent else '-',
                'moves': len(s.failovers), 'moves_text': _times(len(s.failovers)),
                'reserve_note': output_feed.reserve_short_note(s.ring),
                'notes': output_feed.play_notes(s),
                'move_offered': d['move_offered'], 'move_why': d['move_why'],
                'program': '', 'program_times': '',
                # The channel it plays from is named beside the row's own name when it is not the
                # row itself (a group, a sports channel, a copy on another account).
                'via': playing and s.channel_id is not None and not (
                    row is not None and row.kind in output_feed.SINGLE_KINDS
                    and row.row.id == s.channel_id),
                # The provider connection it is on, which several plays may share, and whether it
                # takes one of its own while it is on none yet (connection_groups()).
                'conn': output_feed.connection_of(s), 'no_seat': output_feed.uses_no_seat(s),
                'opening': playing and s.channel_id is not None and s.combined is None,
                'provider_login': current.login_name if current is not None and ride is None else '',
                'host': current.host if current is not None and ride is None else '',
                'chain': [_stretch_view(leg, accounts, tz, h24, live=leg is legs[-1] and current is not None)
                          for leg in legs]}
        own = programs.get(stream_of.get(s.channel_id)) if playing and s.channel_id is not None else None
        if row is not None and row.kind == output_feed.KIND_UP_NEXT:
            view['row_url'] = (url_for('sports.sports_page') if row.row.everything
                               else url_for('sports.league_page', league_id=row.row.league.id))
        elif row is not None and row.kind == output_feed.KIND_SPORTS:
            view['row_url'] = url_for('sports.league_page', league_id=row.row.league.id)
            tuned, _phase = _sports_tuned(sports.get(row.row.row.id, _NO_SPORTS), now, window)
            view['program'] = tuned.title if tuned is not None else ''
            if own is not None and own[0]:
                view['program'], view['program_times'] = own[0], _program_times(own[1], own[2], tz, h24)
        elif row is not None and row.kind == output_feed.KIND_PIP:
            one = row.row
            view['row_url'] = url_for('iptv_output.page', tab=TAB_PIP)
            roles = (pip_channels.ROLE_INSET, pip_channels.ROLE_MAIN) if one.swapped else pip_channels.ROLES
            big, small = (described.get((one.row.id, role)) for role in roles)
            if big is not None and small is not None:
                view['pip'] = {'big': big.title, 'small': small.title}
            view['pip_live'] = _pip_live(s, accounts)
            view['combine_off'] = s.combine_off
        elif row is not None and row.kind in output_feed.SINGLE_KINDS + output_feed.MERGED_KINDS:
            view['row_url'] = (url_for('channels.channel_detail', channel_id=row.row.id)
                               if row.kind in output_feed.SINGLE_KINDS
                               else url_for('channel_groups.group_detail', group_id=row.row.id))
            hit = own if own is not None else programs.get(row.listings_provider_channel_id)
            if hit is not None:
                view['program'] = hit[0] or ''
                view['program_times'] = _program_times(hit[1], hit[2], tz, h24)
        elif row is not None:
            raise ValueError(f'Unknown feed row kind "{row.kind}"')
        view['lead'] = page_logo(row, view['name'])
        out.append(view)
    on = {}
    for view in out:
        on.setdefault(view['conn'], []).append(view)
    for view in out:
        # Who else is on its connection, for "Stop this play" to say what becomes of it.
        view['others'] = [v['device'] or v['client'] for v in (on[view['conn']] if view['conn'] else ())
                          if v is not view]
    return out


def _ride_view(ride: dict) -> dict:
    """The badge of a play read from a recording (output_feed.ride_of()). One whose hand-over is
    still waiting for the file has no name in memory yet, so that one is read."""
    name = ride['name']
    if not name:
        rec = db.session.get(Recording, ride['id'])
        name = (rec.program_title or rec.name) if rec is not None else 'a recording'
    return {'name': name, 'waiting': ride['waiting'],
            'url': url_for('recordings.recording_detail', recording_id=ride['id'])}


def connection_groups(plays: list) -> list:
    """Watching now as it is drawn (design/standard.md 4.9): _watching()'s plays gathered by the
    provider connection they are on, in the order each one's first play started. A group is
    {'plays': its plays, 'shared': whether several people are on it} and, shared, what is said once
    for all of them: the channel (`name`, `url`, `lead`), its program, account, login and host, and
    `n`, how many have a picture (the rest say Connecting themselves)."""
    groups, by_conn = [], {}
    for play in plays:
        group = by_conn.get(play['conn']) if play['conn'] else None
        if group is None:
            group = {'plays': [], 'shared': False}
            groups.append(group)
            if play['conn']:
                by_conn[play['conn']] = group
        group['plays'].append(play)
    for group in groups:
        people = group['plays']
        if len(people) < 2:
            continue
        first = people[0]
        listed = next((p for p in people if p['program']), first)
        reached = next((p for p in people if p['provider_login'] or p['host']), first)
        group.update(
            shared=True, id=first['conn'], n=sum(1 for p in people if not p['starting']),
            name=first['channel_name'], url=first['channel_url'],
            lead={'logo_url': (url_for('channels.channel_logo', channel_id=first['channel_id'])
                               if first['channel_id'] is not None else ''),
                  'initials': initials(first['channel_name'])},
            program=listed['program'], program_times=listed['program_times'], account=first['account'],
            ride=first['ride'],
            provider_login=reached['provider_login'], host=reached['host'])
    return groups


def watching_card(plays: list) -> dict:
    """What a Watching now card draws of `plays` (_watching()), on Home and on the IPTV Output page."""
    return {'watching': plays, 'watching_groups': connection_groups(plays),
            'watching_connections': connections_used(plays),
            'watching_riders': sum(1 for p in plays if p['ride'])}


def connections_used(plays: list) -> int:
    """How many provider connections `plays` (_watching()) use between them: one for each shared
    connection, one for a play still opening its own, and one for each picture of a
    picture-in-picture channel. None for plays read from a recording. From memory."""
    return (len({p['conn'] for p in plays if p['conn'] and not p['no_seat']})
            + sum(1 for p in plays if p['opening'] and not p['conn'])
            + (len(pip_engine.picture_accounts()) if plays else 0))


def play_names(cfg: dict, plays) -> tuple:
    """({feed id: {'name', 'kind_text'}}, {event id: game}) for `plays` (dicts with a
    `feed_id`, and an `event_id` for a sports play): the guide row's name and its kind, as
    Watching now and Recent plays on the IPTV Output page name a play (_watching, _recent), and
    the game a sports play is, for a page that lists plays without the rest of this one (the
    dashboard). A row no longer in the catalog is left out, and its play keeps its label. One
    catalog read, and none with no play to name: 0.2 s measured on a guide of 105 rows
    (dev/changelog/1746)."""
    from .database import SportsEvent
    from .sports_data import event_game_name
    plays = list(plays)
    ids = {p['feed_id'] for p in plays}
    if not ids:
        return {}, {}
    names = {r.feed_id: {'name': r.name, 'kind_text': KIND_TEXT[r.kind]}
             for r in output_feed.catalog(cfg, everything=True) if r.feed_id in ids}
    event_ids = {p.get('event_id') for p in plays} - {None}
    games = ({e.id: event_game_name(e) for e in SportsEvent.query.filter(SportsEvent.id.in_(event_ids))}
             if event_ids else {})
    return names, games


def _ask_line(s) -> str:
    """What Watching now says while a TV has "Are you still watching?" up, or ''."""
    left = output_feed.seconds_to_answer(s)
    if left is None:
        return ''
    when = 'in under a minute' if left < 60 else f'in about {counted(round(left / 60), "minute")}'
    return f'The TV is asking "Are you still watching?" It stops {when} if nobody answers.'


def _waiting_text(s) -> str:
    """What Watching now says a play on the waiting screen is waiting for, or ''."""
    if s.state != output_feed.STATE_WAITING:
        return ''
    from .sports_screen import HELD_CHANNELS_FAILED, HELD_NO_CONNECTION, HELD_NO_SLOT
    if s.screen_held == HELD_NO_SLOT:
        why = 'On now, waiting for one of the "IPTV players at once" slots'
    elif s.screen_held == HELD_NO_CONNECTION:
        why = 'On now, waiting for a free connection on an account that lists it'
    elif s.screen_held == HELD_CHANNELS_FAILED:
        why = 'On now, every channel showing it stopped working - trying them again'
    elif s.screen_held is None:
        why = ''
    else:
        raise ValueError(f'Unknown reason a game is held "{s.screen_held}"')
    game = f'Waiting for {s.waiting_for}' if s.waiting_for else 'Nothing scheduled'
    return f'{game}. {why}' if why else game


def stop_channels(play, legs) -> list:
    """The channels a finished play's line offers the stop-using dialog for (dev/changelog/2018):
    each channel it was on, in the order it played them, once each, as {'id', 'name'}. A
    stretch's channel when it kept stretches, else the one the line names; a channel deleted since
    has had its id cleared (detach_channel_references) and is not offered. A refused play names
    none."""
    if play.kind == FEED_PLAY_REFUSED:
        return []
    out, seen = [], set()
    for cid, name in [(leg.channel_id, leg.channel_name) for leg in legs] or [(play.channel_id, play.channel_name)]:
        if cid is None or cid in seen:
            continue
        seen.add(cid)
        out.append({'id': cid, 'name': name or '-'})
    return out


#: The most people a finished play's line names as sharing its connection; the rest are a count.
SHARED_NAMES = 3


def shared_text(play) -> str:
    """Who a finished play shared a provider connection with, as the end of "Played X for 2h", or
    ''. The owner's pages only. Each is said by login, or by TV or address where the login would
    not tell them apart from this play or from each other."""
    if not play.shared_with:
        return ''
    try:
        told = [(x.get('login') or '', x.get('who') or '', int(x['seconds']))
                for x in json.loads(play.shared_with)]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        log.warning('Play %s: who it shared its connection with cannot be read (%s)', play.id, exc)
        return ''
    logins = Counter(login for login, _who, _seconds in told)
    named = [(login if login and login != play.feed_login and logins[login] == 1 else who or login or 'another player',
              seconds) for login, who, seconds in told]
    shown, rest = named[:SHARED_NAMES], len(named) - SHARED_NAMES
    more = [counted(rest, 'other', 'others')] if rest > 0 else []
    if all(play.seconds - seconds <= output_feed.SHARED_MIN_SECONDS for _name, seconds in named):
        return f', all of it shared with {join_labels([name for name, _seconds in shown] + more)}'
    return f', shared with {join_labels([f"{name} for {fmt_duration(seconds)}" for name, seconds in shown] + more)}'


def ridden_text(play, legs) -> str:
    """How much of a finished play was read from a recording, for "Played X for 44m", or ''. Its
    stretches say so. Seconds of one or the other at a hand-over are not worth a word."""
    ridden = sum(leg.seconds or 0 for leg in legs if leg.rode_recording_id is not None)
    own = sum(leg.seconds or 0 for leg in legs if leg.rode_recording_id is None)
    if own <= output_feed.SHARED_MIN_SECONDS and ridden >= own and any(
            leg.rode_recording_id is not None for leg in legs):
        return ' from a recording, no connection of its own'
    return f', {fmt_duration(ridden)} of it from a recording' if ridden > output_feed.SHARED_MIN_SECONDS else ''


def linked_text(text: str, channels: list) -> list:
    """A play line's stored message as [{'text', 'url'}] parts, each quoted channel name the play
    was on a link to that channel's page, so every channel it moved between can be opened from
    the line, not only the last. `channels` is stop_channels()' list. The message keeps names,
    not ids, so a name two of the play's channels share (copies of one stream on two accounts)
    stays text: the line's chain names each with its account."""
    ids = {}
    for ch in channels:
        ids.setdefault(ch['name'], set()).add(ch['id'])
    names = sorted((n for n, found in ids.items() if len(found) == 1), key=len, reverse=True)
    if not text or not names:
        return [{'text': text, 'url': ''}] if text else []
    parts, at = [], 0
    for m in re.finditer('"(' + '|'.join(re.escape(n) for n in names) + ')"', text):
        (cid,) = ids[m.group(1)]
        parts.append({'text': text[at:m.start(1)], 'url': ''})
        parts.append({'text': m.group(1), 'url': url_for('channels.channel_detail', channel_id=cid)})
        at = m.end(1)
    parts.append({'text': text[at:], 'url': ''})
    return [p for p in parts if p['text']]


def rewind_card(fcfg: dict) -> dict:
    """Pause and rewind's rows on the Settings tab: the switch, and the two sentences that put
    a size beside the length and the free space beside the folder (dev/changelog/2453)."""
    from . import rewind
    on, keep, root = output_feed.rewind_settings(fcfg)
    minutes = int(keep // 60)
    each = rewind.estimate_bytes(minutes)
    viewers = int(fcfg.get('max_viewers') or 1)
    size = (f'At {counted(minutes, "minute")} that is about {fmt_bytes(each)} for each channel a ChannelBin TV '
            f'is watching, at {rewind.ESTIMATE_BITS_PER_SECOND / 1e6:g} Mbps')
    if viewers > 1:
        size += f', so up to {fmt_bytes(each * viewers)} with {viewers} players allowed at once'
    free = rewind.free_bytes(root)
    where = rewind.root_folder(root)
    if free is None:
        room = f'ChannelBin cannot read how much room {where} has.'
    elif free < each + rewind.FREE_FLOOR_BYTES:
        room = (f'{where} has {fmt_bytes(free)} free, which is too little for the length set: a channel '
                'plays without pause and rewind, and the TV says why.')
    else:
        room = f'{where} has {fmt_bytes(free)} free.'
    return {'on': on, 'minutes': minutes, 'dir': root, 'size': size + '.', 'room': room}


def commercials_card(fcfg: dict) -> dict:
    """The switches for commercials on the Settings tab, and what finding them is doing now."""
    from .commercials import live
    return {'on': fcfg.get('find_commercials') is True, 'mute': fcfg.get('mute_commercials') is True,
            'status': live.status_words()}


def _recent(args, mode: str, by_feed: dict, accounts: dict, now, tz, h24) -> dict:
    """One page of Recent plays and the chips' counts: two queries, and one more for the stretches
    of every line shown (dev/changelog/2017). A line that names the channel it played links it and
    its account from the ids the line kept: a channel deleted since has had its id cleared
    (detach_channel_references) and reads as text, as does an account no longer there."""
    from . import db
    since = now - timedelta(days=output_feed.PLAY_LOG_DAYS)
    counts = dict(db.session.query(OutputFeedPlay.kind, db.func.count(OutputFeedPlay.id))
                  .filter(OutputFeedPlay.at >= since).group_by(OutputFeedPlay.kind).all())
    total = sum(counts.values())
    # A kind the current mode never writes still gets its chip while the log holds some, so
    # nothing kept from before a change of mode is unreachable.
    if mode == output_feed.MODE_PROXY:
        kinds = [FEED_PLAY_ENDED, FEED_PLAY_REFUSED]
    elif mode == output_feed.MODE_MIXED:
        kinds = [FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED, FEED_PLAY_REFUSED]
    elif mode == output_feed.MODE_REDIRECT:
        kinds = [FEED_PLAY_REDIRECTED, FEED_PLAY_REFUSED]
    else:
        raise ValueError(f'Unknown feed mode "{mode}"')
    # A picture-in-picture play's small-picture lines get a chip only while there are some.
    kinds += [k for k in (FEED_PLAY_ENDED, FEED_PLAY_REDIRECTED, FEED_PLAY_PICTURE)
              if k not in kinds and counts.get(k)]
    picked = args.get('plays', PLAYS_ALL)
    if picked not in kinds:
        picked = PLAYS_ALL
    shown = total if picked == PLAYS_ALL else counts.get(picked, 0)
    pages = max(1, -(-shown // PLAYS_PER_PAGE))
    try:
        page = int(args.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    page = min(max(1, page), pages)
    q = OutputFeedPlay.query.filter(OutputFeedPlay.at >= since)
    if picked != PLAYS_ALL:
        q = q.filter(OutputFeedPlay.kind == picked)
    found = (q.order_by(OutputFeedPlay.at.desc(), OutputFeedPlay.id.desc())
             .offset((page - 1) * PLAYS_PER_PAGE).limit(PLAYS_PER_PAGE).all())
    # The Overview's few newest, whatever the Activity tab is filtered on: the same page when it
    # is unfiltered and on its first page, else one more query of LATEST_PLAYS rows.
    newest = (found[:LATEST_PLAYS] if picked == PLAYS_ALL and page == 1 else
              OutputFeedPlay.query.filter(OutputFeedPlay.at >= since)
              .order_by(OutputFeedPlay.at.desc(), OutputFeedPlay.id.desc()).limit(LATEST_PLAYS).all())
    legs = {}
    ended = {p.id for p in list(found) + list(newest) if p.kind == FEED_PLAY_ENDED}
    if ended:
        for leg in (OutputFeedPlayStretch.query.filter(OutputFeedPlayStretch.play_id.in_(ended))
                    .order_by(OutputFeedPlayStretch.play_id, OutputFeedPlayStretch.position).all()):
            legs.setdefault(leg.play_id, []).append(leg)

    def clock(dt):
        return format_local(dt, 'clock', tz=tz, h24=h24)

    def played(play, lead, tail):
        return {'lead': lead, 'tail': tail,
                'channel': {'name': play.channel_name or '-',
                            'url': (url_for('channels.channel_detail', channel_id=play.channel_id)
                                    if play.channel_id is not None else '')},
                'account': accounts.get(play.account_id) if play.account_id is not None else None}

    def line_of(play):
        row = by_feed.get(play.feed_id)
        # The stored message names the row the way the log does ("group 2 (USA)"); the
        # column beside it already says which row, in the name the user knows.
        text = (play.message or '').replace(f' for {play.label}', '')
        name = row.name if row else play.label
        line = {'id': play.id, 'kind': play.kind, 'when': f'{day_label(play.at, now, tz)}, {clock(play.at)}',
                'client': play.client or '-', 'login': play.feed_login or '',
                'name': name, 'lead': page_logo(row, name),
                'text': text, 'detail': '', 'played': None, 'chain': [], 'program': ''}
        if play.kind == FEED_PLAY_ENDED:
            line['badge'] = ('b-abort', 'Ended')
            line['chain'] = [_stretch_view(leg, accounts, tz, h24) for leg in legs.get(play.id, ())]
            # What was on when the player tuned in: the first stretch's listing.
            line['program'] = line['chain'][0]['program'] if line['chain'] else ''
            ridden = ridden_text(play, legs.get(play.id, ()))
            line['played'] = played(play, 'Played', f' for {fmt_duration(play.seconds)}{ridden}{shared_text(play)}')
            line['moves_text'] = (f'moved to another channel {_times(play.moves)}' if play.moves else '')
        elif play.kind == FEED_PLAY_REFUSED:
            line['badge'] = ('b-warn', 'Refused')
            line['detail'] = (f'Asked {play.count} times, last at {clock(play.at)}'
                              if play.count > 1 else 'Asked once')
        elif play.kind == FEED_PLAY_REDIRECTED:
            line['badge'] = ('b-sched', 'Sent to the provider')
            line['played'] = played(play, 'To', '. ChannelBin cannot see when it stopped.')
        elif play.kind == FEED_PLAY_PICTURE:
            # A picture-in-picture play's small picture: back on a channel, or stopped and why.
            if play.reason == FEED_PICTURE_BACK:
                line['badge'] = ('b-sched', 'Small picture back')
                line['played'] = played(play, 'On', '')
            elif play.reason == FEED_PICTURE_STOPPED:
                line['badge'] = ('b-warn', 'Small picture stopped')
            elif play.reason == FEED_PICTURE_CARD:
                line['badge'] = ('b-warn', 'Small picture on its card')
            else:
                raise ValueError(f'Unknown small-picture line "{play.reason}"')
        else:
            raise ValueError(f'Unknown play kind "{play.kind}"')
        line['stop'] = stop_channels(play, legs.get(play.id, ()))
        line['text_parts'] = linked_text(text, line['stop'])
        return line

    lines = [line_of(play) for play in found]
    latest = lines[:LATEST_PLAYS] if picked == PLAYS_ALL and page == 1 else [line_of(play) for play in newest]

    def link(kind, to_page=1):
        params = {'tab': TAB_ACTIVITY}
        if kind != PLAYS_ALL:
            params['plays'] = kind
        if to_page > 1:
            params['page'] = to_page
        return url_for('iptv_output.page', **params)

    chips = [{'key': PLAYS_ALL, 'label': 'All', 'n': total, 'url': link(PLAYS_ALL)}]
    chips += [{'key': k, 'label': _PLAY_CHIPS[k], 'n': counts.get(k, 0), 'url': link(k)}
              for k in kinds]
    first = (page - 1) * PLAYS_PER_PAGE
    return {'lines': lines, 'latest': latest, 'total': total, 'counts': counts,
            'chips': chips, 'picked': picked, 'days': output_feed.PLAY_LOG_DAYS,
            'pager': None if pages == 1 else {
                'text': f'{first + 1}-{first + len(lines)} of {shown}',
                'newer': link(picked, page - 1) if page > 1 else '',
                'older': link(picked, page + 1) if page < pages else ''}}


#: A channel's play entry on its Activity timeline (channel_plays()): on the channel now, a
#: redirect-mode tune-in, or a stretch that is over. _timeline_kinds.html keys a tone on each.
PLAY_STATE_ON = 'on'
PLAY_STATE_REDIRECT = 'redirect'
PLAY_STATE_OVER = 'over'


def channel_plays(channel_id: int, cfg: dict) -> list:
    """The IPTV output plays one channel served, for its Activity timeline (dev/changelog/2020),
    each [when it started on the channel, its view]: every stored stretch on the channel
    (dev/changelog/2017), the stretches on it of a play still running (from memory), a
    redirect-mode tune-in to it, and an ended play kept from before stretches were that never
    moved and streamed from a provider, so the whole play was this channel's. A play from then
    that moved is left out: nothing says how its time split. Five queries at most, whatever the
    count: the stretches with their lines, the lines with none, the accounts, and the catalog
    and games play_names() reads for the rows' names, which none is read for with no play."""
    stored = (db.session.query(OutputFeedPlayStretch, OutputFeedPlay)
              .join(OutputFeedPlay, OutputFeedPlay.id == OutputFeedPlayStretch.play_id)
              .filter(OutputFeedPlayStretch.channel_id == channel_id).all())
    whole = (OutputFeedPlay.query
             .filter(OutputFeedPlay.channel_id == channel_id, _whole_play_filter()).all())
    live = []
    for s in output_feed.live_sessions():
        legs = output_feed.stretches_now(s)
        playing = s.state in (output_feed.STATE_STARTING, output_feed.STATE_STREAMING)
        for i, leg in enumerate(legs):
            if leg.channel_id == channel_id:
                live.append((s, leg, i == len(legs) - 1 and playing and s.channel_id == channel_id))
    return _play_entries(stored, whole, live, cfg)


def feed_plays(feed_id: int, cfg: dict) -> list:
    """The IPTV output plays of one row of the output, for a merged channel's Activity timeline
    (dev/changelog/2363): channel_plays()'s entries, chosen by the row that was asked for and
    not by the channel that served it, so every stretch of each play is here, each named for
    the channel it was on. The same five queries at most."""
    stored = (db.session.query(OutputFeedPlayStretch, OutputFeedPlay)
              .join(OutputFeedPlay, OutputFeedPlay.id == OutputFeedPlayStretch.play_id)
              .filter(OutputFeedPlay.feed_id == feed_id).all())
    whole = OutputFeedPlay.query.filter(OutputFeedPlay.feed_id == feed_id, _whole_play_filter()).all()
    live = []
    for s in output_feed.live_sessions():
        if s.feed_id != feed_id:
            continue
        legs = output_feed.stretches_now(s)
        playing = s.state in (output_feed.STATE_STARTING, output_feed.STATE_STREAMING)
        for i, leg in enumerate(legs):
            live.append((s, leg, i == len(legs) - 1 and playing))
    return _play_entries(stored, whole, live, cfg, by_channel=True)


def _whole_play_filter():
    """A line of the play log that is one stretch by itself: a redirect-mode tune-in, or an
    ended play kept from before stretches were that never moved and streamed from a provider."""
    has_stretch = (db.session.query(OutputFeedPlayStretch.id)
                   .filter(OutputFeedPlayStretch.play_id == OutputFeedPlay.id).exists())
    return db.or_(OutputFeedPlay.kind == FEED_PLAY_REDIRECTED,
                  db.and_(OutputFeedPlay.kind == FEED_PLAY_ENDED, OutputFeedPlay.moves == 0,
                          db.or_(OutputFeedPlay.account_seconds.is_(None),
                                 OutputFeedPlay.account_seconds != '{}'),
                          ~has_stretch))


def _play_entries(stored: list, whole: list, live: list, cfg: dict, by_channel: bool = False) -> list:
    """channel_plays()'s and feed_plays()'s entries from what each chose: `stored` (stretch,
    its line), `whole` lines that are one stretch, `live` (session, stretch, on it now).
    `by_channel` names an entry for the channel its stretch was on (`name_url` links it) in
    place of the row that was asked for, which on a merged channel's page is the page itself."""
    from types import SimpleNamespace
    if not (stored or whole or live):
        return []
    account_ids = ({leg.account_id for leg, _p in stored} | {p.account_id for p in whole}
                   | {leg.account_id for _s, leg, _n in live}) - {None}
    accounts = ({a.id: a for a in Account.query.filter(Account.id.in_(account_ids))}
                if account_ids else {})
    names = {}
    if not by_channel:
        names, _games = play_names(cfg, [{'feed_id': p.feed_id} for _l, p in stored]
                                   + [{'feed_id': p.feed_id} for p in whole]
                                   + [{'feed_id': s.feed_id} for s, _l, _n in live])
    tz, h24 = get_display_tz(), is_24h()
    history = url_for('iptv_output.page', tab=TAB_ACTIVITY)

    def view(feed_id, label, client, feed_login, leg, moves, *, redirect=False, now=False, running=False):
        # `state` keys the entry's tone in _timeline_kinds.html: on this channel now, a redirect,
        # or a stretch that is over. `running` is a play still live, wherever it is now, which
        # Watching now shows and Recent plays does not yet.
        named = names.get(feed_id)
        stretch = _stretch_view(leg, accounts, tz, h24, live=now)
        return {'name': (stretch['channel']['name'] if by_channel
                         else named['name'] if named else label),
                'name_url': stretch['channel']['url'] if by_channel else '',
                'kind_text': named['kind_text'] if named else '',
                'client': client or '-', 'feed_login': feed_login or '', 'moves': moves,
                'moves_text': f'the play changed channel {_times(moves)}' if moves else '',
                'redirect': redirect, 'leg': stretch,
                'state': PLAY_STATE_ON if now else PLAY_STATE_REDIRECT if redirect else PLAY_STATE_OVER,
                'running': running, 'url': url_for('iptv_output.page') if running else history}

    out = [[leg.started_at, view(p.feed_id, p.label, p.client, p.feed_login, leg, p.moves)]
           for leg, p in stored]
    for p in whole:
        redirect = p.kind == FEED_PLAY_REDIRECTED
        # The line as one stretch: from the tune-in to its end, on the account it names.
        leg = SimpleNamespace(id=p.id, channel_id=p.channel_id, channel_name=p.channel_name,
                              account_id=p.account_id, login_name=None, host=None,
                              started_at=p.first_at, seconds=p.seconds,
                              left_reason=None if redirect else p.reason, program=None,
                              program_start=None, program_stop=None, skipped=None)
        out.append([p.first_at, view(p.feed_id, p.label, p.client, p.feed_login, leg, 0, redirect=redirect)])
    for s, leg, now in live:
        out.append([leg.started_at or s.started_at,
                    view(s.feed_id, s.label, s.client, s.feed_login, leg, len(s.failovers), now=now,
                         running=True)])
    return out


def _held_choices(limit: int, held: int) -> list:
    """The "Recordings leave alone" choices for an account with `limit` connections. Short
    on purpose: what choosing all of them costs is said under the select (`held_all`), since
    inside the choice it made the column wider than a card beside the sidebar holds."""
    out = []
    for n in range(limit + 1):
        if n == 0:
            label = 'None'
        elif n == limit:
            label = 'The only one' if limit == 1 else f'All {limit}'
        else:
            label = f'{n} of {limit}'
        out.append({'n': n, 'label': label, 'selected': n == min(held, limit)})
    return out


def _accounts(rows, sessions, accounts: dict, cfg: dict, fcfg: dict) -> list:
    """The Accounts card's rows. "Recordings leave alone" is offered in every mode that
    redirects a play, since only a redirected play is out of ChannelBin's sight."""
    allowed = output_feed.allowed_account_ids(fcfg)
    held = output_feed.held_seats_map(fcfg)
    redirects = output_feed.redirects_some(fcfg)
    limits = (connlim.limits_for_accounts(
        accounts.values(), (cfg.get('accounts') or {}).get('default_max_connections', 1))
        if redirects else {})
    included = {a: 0 for a in accounts}
    for row in rows:
        if not row.on_output or row.held_state:
            continue
        if row.kind in output_feed.SINGLE_KINDS:
            on = set(row.accounts)      # every account that carries the channel can play it
        elif row.kind in output_feed.MERGED_KINDS:
            on = {m.channel.account_id for m in row.row.memberships if m.recording_enabled}
        elif row.kind == output_feed.KIND_SPORTS:
            on = set()      # a sports channel plays from whichever account lists the game then
        elif row.kind == output_feed.KIND_UP_NEXT:
            on = set()      # ChannelBin's own picture: no account at all
        elif row.kind == output_feed.KIND_PIP:
            on = set()      # each picture plays from whichever account has it then
        else:
            raise ValueError(f'Unknown feed row kind "{row.kind}"')
        for account_id in on:
            if account_id in included:
                included[account_id] += 1
    streams, on_conn = Counter(), {}
    # Beside the players, the connections they use between them: several may share one, and one
    # reading a recording uses none.
    for s in sessions:
        streams[s.account_id] += 1
        if output_feed.uses_no_seat(s):
            continue
        on_conn.setdefault(s.account_id, set()).add(output_feed.connection_of(s) or s.id)
    # A picture-in-picture play names no account itself: its two pictures each hold a
    # connection, shared by every play of the row (DESIGN-pip-channels.md 8.1).
    for n, account_id in enumerate(pip_engine.picture_accounts()):
        streams[account_id] += 1
        on_conn.setdefault(account_id, set()).add(f'picture {n}')
    out = []
    for account in sorted(accounts.values(), key=lambda a: (a.name.lower(), a.id)):
        view = {'account': account, 'on': allowed is None or account.id in allowed,
                'included': included[account.id], 'streams': streams[account.id],
                'connections_used': len(on_conn.get(account.id, ()))}
        if redirects:
            view['connections'] = limits[account.id]
            view['held'] = _held_choices(limits[account.id], held.get(account.id, 0))
            view['held_all'] = held.get(account.id, 0) >= limits[account.id] > 0
        out.append(view)
    return out


def _logins(sessions, rows, accounts: dict, now: datetime, tz, h24: bool) -> list:
    """The Logins card: one query, each login's live plays counted from the
    plays already in hand (dev/changelog/1760), its channels from the catalog already in hand
    (dev/changelog/1764), and its own accounts (dev/changelog/1765) named from `accounts`
    ({id: Account}, already loaded). A login's own accounts are applied to that catalog in
    memory (output_feed.left_out_for_login), never by asking for it again. Its time watched is
    its stored total and its live plays' time so far (dev/changelog/1858)."""
    playing, live_seconds = {}, {}
    mono = time.monotonic()
    for s in sessions:
        if s.feed_login_id is not None:
            playing[s.feed_login_id] = playing.get(s.feed_login_id, 0) + 1
            if s.started_mono:
                live_seconds[s.feed_login_id] = (live_seconds.get(s.feed_login_id, 0)
                                                 + max(0.0, mono - s.started_mono))
    from .output_arrangement import logins_with_own
    existing = {output_feed.lineup_key(r.feed_id) for r in rows}
    # A league's numbered channels are one choice (dev/changelog/1842): its pick is what a login
    # chose, and each number comes and goes with its games, so none is counted on its own.
    # A dynamic category's channels are one choice the same way (dev/changelog/1870).
    numbered = {r.feed_id for r in rows if _whole_pick(r) is not None}
    picks_there = (existing - numbered) | {_whole_pick(r) for r in rows if _whole_pick(r) is not None}
    by_league = output_feed.numbered_by_league(None)
    by_category = output_feed.members_by_category(None)
    arranged = logins_with_own()
    out = []
    for row in OutputFeedLogin.query.order_by(db.func.lower(OutputFeedLogin.name),
                                              OutputFeedLogin.id).all():
        lineup, own = output_feed.lineup_of(row, by_league, by_category), output_feed.accounts_of(row)
        # The choices it leaves out that the output still has, offered now or not; one deleted
        # since is not counted (dev/changelog/1787). A number left out by itself before a league
        # was one choice is counted as its league.
        left_out = (len(_as_choices(output_feed.excluded_of(row, by_league, by_category), rows) & picks_there)
                    if lineup is None else 0)
        view = {'id': row.id, 'name': row.name, 'initials': initials(row.name), 'username': row.username,
                'on': row.enabled,
                'max_streams': row.max_streams, 'playing': playing.get(row.id, 0),
                'everything': lineup is None and not left_out, 'left_out': left_out,
                'own_accounts': own is not None,
                'provider_direct': bool(row.provider_direct),
                'full_refusals': bool(row.full_refusals),
                'can_record': bool(row.can_record),
                'can_watch_recordings': bool(row.can_watch_recordings),
                'is_guest': bool(row.is_guest), 'guest_move': row.guest_move,
                'guest_move_keep': row.guest_move_keep,
                'ask_after_minutes': row.ask_after_minutes,
                'can_rewind': bool(row.can_rewind),
                'guest_text': _guest_text(row) if row.is_guest else '',
                # Anything of its own on Channels on the IPTV output (dev/changelog/1804).
                'own_arrangement': row.id in arranged or row.category_order is not None}
        view.update(_watched(row, playing.get(row.id, 0), live_seconds.get(row.id, 0), now, tz, h24))
        if own is not None:
            names = sorted((accounts[a].name for a in own if a in accounts), key=str.lower)
            view['accounts_text'] = join_labels(names) if names else 'None'
            gone = sum(1 for a in own if a not in accounts)
            view['accounts_gone_text'] = f'{counted(gone, "picked account")} deleted since' if gone else ''
        if lineup is not None:
            # What its IPTV player lists (a swapped copy is a channel of its own there), the
            # picks it does not list because the output does not offer them right now, and
            # those its own accounts leave out.
            listed, by_accounts = set(), set()
            for r in rows:
                why = (output_feed.left_out_for_login(r, own)
                       if r.on_output and not r.category_hidden and not r.held_state else None)
                if why == '':
                    listed.add(output_feed.lineup_key(r.feed_id))
                elif why in output_feed.LOGIN_LEFT_OUT:
                    by_accounts.add(output_feed.lineup_key(r.feed_id))
            view['channels_text'] = counted(len(lineup & listed), 'channel')
            view['channels_off_accounts'] = len(lineup & by_accounts)
            view['channels_off'] = len((lineup & existing) - listed - by_accounts - numbered)
        out.append(view)
    return out


def _guest_text(row) -> str:
    """What a guest's TVs may do about a bad channel, for the login's line."""
    if row.guest_move == GUEST_MOVE_OFF:
        return 'Its TVs cannot switch a play to another channel when something is wrong with it.'
    if row.guest_move == GUEST_MOVE_SET:
        label = next(k['label'] for k in SET_KEEP_OPTIONS if k['code'] == row.guest_move_keep)
        return ('Its TVs can switch a play to another channel when something is wrong with it, with your '
                f'answer for what to avoid the channel for: {label}.')
    if row.guest_move == GUEST_MOVE_CHOOSE:
        return ('Its TVs can switch a play to another channel when something is wrong with it, and choose '
                'what to avoid the channel for. Their answers are kept for everyone.')
    raise ValueError(f'Unknown guest move "{row.guest_move}"')


def _watched(row, playing: int, live_seconds: float, now: datetime, tz, h24: bool) -> dict:
    """A login's Watched cell (dev/changelog/1858): its total time watched with its live plays'
    time so far, when it last watched, and the day the count starts."""
    seconds = (row.watched_seconds or 0) + int(live_seconds)
    if playing:
        last, last_tip = 'Watching now', ''
    elif row.last_watched_at is not None:
        last = f'Last watched {ago(row.last_watched_at, now)}'
        last_tip = format_local(row.last_watched_at, 'day_datetime', tz=tz, h24=h24)
    else:
        last, last_tip = 'Never watched', ''
    since = row.watched_since or row.created_at
    return {'watched_text': fmt_duration(seconds) if seconds else 'None',
            'last_text': last, 'last_tip': last_tip,
            'watched_since': format_local(since, 'date', '', tz=tz, h24=h24)}


#: What the Choose channels dialog says of a row the output does not offer right now.
LINEUP_TAKEN_OFF = 'Taken off the output'


def _is_numbered(row) -> bool:
    """Whether catalog row `row` is one of a league's numbered sports channels."""
    return row.kind == output_feed.KIND_SPORTS and not row.row.is_team


def _whole_pick(row):
    """The lineup key a row is picked by when it is not picked as itself: a league's numbered
    channel by its league (output_feed.league_pick()), a dynamic category's channel by its
    category (output_feed.category_pick()). None for a row picked by its own feed id."""
    if _is_numbered(row):
        return output_feed.league_pick(row.row.league.id)
    if row.kind in output_feed.DYNAMIC_KINDS + output_feed.LISTED_KINDS:
        return output_feed.category_pick(row.dynamic_category)
    return None


def _as_choices(keys, rows) -> set:
    """Lineup `keys` as the Choose channels dialog's choices: a league's numbered channel is its
    league's pick, and a dynamic category's channel its category's (_whole_pick())."""
    whole = {r.feed_id: _whole_pick(r) for r in rows if _whole_pick(r) is not None}
    return {whole.get(k, k) for k in keys}


def numbered_summary(total: int, listed: int, tail: str = '') -> str:
    """What a league's numbered channels come to right now, for the one row each page gives
    them (Channels on the IPTV output, the IPTV Output page and its Choose channels dialog,
    dev/changelog/1842): how many, how many an IPTV player lists, and that the rest come back.
    `tail` follows the count."""
    lead = counted(total, 'numbered sports channel') + tail
    rest = total - listed
    if not rest:
        return lead
    if listed:
        return f'{lead}. {listed} listed right now; the other {rest} come back on a day they have a game'
    return f'{lead}. None listed right now; each comes back on a day it has a game'


def lineup_choices(cfg: dict, lineup, accounts=None, excluded=frozenset()) -> dict:
    """The Choose channels dialog's list (routes/iptv_output.py::login_channels): every row the
    output has, in its order, offered right now or not, a picture-in-picture channel's swapped
    copy folded into its channel, a league's numbered channels folded into one choice whose id is
    the league's pick (dev/changelog/1842), and which of them `lineup` picks (None for
    everything) or `excluded` leaves out (dev/changelog/1787) - `mode` says which. A league
    picked by one of its numbers, from before a league was one choice, reads as picked, and the
    next save stores the league. A pick of a row the output no longer has at all is not listed,
    so the next save drops it. `accounts` is the login's own account list (None for the
    output's), which says which rows its player would leave out (output_feed.left_out_for_login,
    dev/changelog/1765)."""
    choices, by_key, counts = [], {}, {}
    rows = output_feed.catalog(cfg, everything=True)
    searched = {}
    own = {output_feed.category_pick(r.dynamic_category) for r in rows if r.kind in output_feed.LISTED_KINDS}
    for r in rows:
        if r.kind in output_feed.DYNAMIC_KINDS + output_feed.LISTED_KINDS:
            # A category a search fills is one choice (dev/changelog/1870): its pick stands for
            # every channel it holds now and any that join later.
            key = output_feed.category_pick(r.dynamic_category)
            if key not in by_key:
                by_key[key] = {'id': key, 'name': r.category, 'sent_as': '', 'category': r.category,
                               'num': r.num, 'off': '', 'swapped': False}
                choices.append(by_key[key])
                searched[key] = [0, 0]
            searched[key][0] += 1
            searched[key][1] += 1 if r.offered and not output_feed.left_out_for_login(r, accounts) else 0
            continue
        if _is_numbered(r):
            key = output_feed.league_pick(r.row.league.id)
            if key not in by_key:
                by_key[key] = {'id': key, 'name': r.name, 'sent_as': '', 'category': r.category,
                               'num': r.num, 'off': '', 'swapped': False}
                choices.append(by_key[key])
                counts[key] = [r.name, 0, 0]
            first, total, listed = counts[key]
            total += 1
            listed += 1 if r.offered and not output_feed.left_out_for_login(r, accounts) else 0
            counts[key] = [first, total, listed]
            by_key[key]['name'] = f'{first} to {r.name}' if total > 1 else first
            continue
        key = output_feed.lineup_key(r.feed_id)
        if key in by_key:
            by_key[key]['swapped'] = True     # the swapped copy, right after its channel
            continue
        why = output_feed.left_out_for_login(r, accounts)
        if not r.on_output:
            off = LINEUP_TAKEN_OFF
        elif why in output_feed.LOGIN_LEFT_OUT:
            off = f'Not for this login: {why}'
        elif why:
            off = f'Not on the output now: {why}'
        else:
            off = ''
        by_key[key] = {'id': key, 'name': r.name, 'sent_as': r.sent_name if r.sent_name != r.name else '',
                       'category': r.category, 'num': r.num,
                       'off': off, 'swapped': False}
        choices.append(by_key[key])
    for key, (_first, total, listed) in counts.items():
        by_key[key]['league'] = f'{numbered_summary(total, listed)}. Picked as one, with any it adds later'
    for key, (total, listed) in searched.items():
        rest = f', {listed} listed now' if listed != total else ''
        source = 'you put in it' if key in own else 'from its channel collection'
        by_key[key]['league'] = (f"{counted(total, 'channel')} {source}{rest}. Picked as one, "
                                 'with any that join later')
    if lineup is not None:
        mode, picks = output_feed.LINEUP_ONLY, lineup
    elif excluded:
        mode, picks = output_feed.LINEUP_EXCEPT, excluded
    else:
        mode, picks = output_feed.LINEUP_ALL, ()
    # A league picked by some of its numbers alone shows ticked, so the dialog says what it holds
    # now and what a save turns it into, never widening a login in silence.
    for r in rows:
        key = _whole_pick(r)
        if key is not None and key not in picks and r.feed_id in picks:
            one = by_key[key]
            alone = one.setdefault('alone', [])
            alone.append(r.name)
            verb = 'Picked' if mode == output_feed.LINEUP_ONLY else 'Left out'
            whole = 'gives this login' if mode == output_feed.LINEUP_ONLY else 'leaves out'
            what = 'numbered channels' if _is_numbered(r) else 'channels, and any that join later'
            named = join_labels(alone) if len(alone) <= 3 else f'{len(alone)} of its channels'
            one['off'] = f'{verb} now by {named} alone. Saving {whole} every one of its {what}'
    for one in choices:
        one.pop('alone', None)
    return {'mode': mode, 'picked': sorted(k for k in _as_choices(picks, rows) if k in by_key),
            'rows': choices}


def account_choices(cfg: dict, accounts) -> dict:
    """The Choose accounts dialog's list (routes/iptv_output.py::login_accounts): every account
    by name, whether the output's own list has it (`on_output`), and which `accounts` (a login's
    own list, None for the output's) picks. A pick of an account since deleted is not listed,
    so the next save drops it. One query."""
    allowed = output_feed.allowed_account_ids(output_feed.feed_config(cfg))
    rows = sorted(Account.query.all(), key=lambda a: (a.name or '').lower())
    ids = {a.id for a in rows}
    return {'own': accounts is not None,
            'picked': sorted(a for a in (accounts or ()) if a in ids),
            'accounts': [{'id': a.id, 'name': a.name,
                          'on_output': allowed is None or a.id in allowed} for a in rows]}


def _tv_outside(cfg: dict) -> dict:
    """The public port as ChannelBin TV sees it (public_listener.reach()), for the TVs card:
    `say` is one of public_listener.REACH_STATES, and `https` whether the outside address is an
    https one, the only kind a TV outside is answered on. Config and memory, no query."""
    found = public_listener.reach(cfg, public_listener.SERVICE_PLAYER_API)
    return {**found, 'https': found['url'].lower().startswith('https://'),
            'port_set': bool(found['port']),
            'states': {s.replace('-', '_'): s for s in public_listener.REACH_STATES}}


def _public(cfg: dict, connect_server: str, tz, h24) -> dict:
    """The public port as the IPTV output sees it, the address people outside use and the
    addresses locked out after wrong logins, for the Logins card (dev/changelog/1761). No query:
    the listener's status and the lockout counts are in memory. `serving` is the port open AND
    the output switched to answer on it."""
    listener = public_listener.status()
    url = public_listener.public_url(cfg)
    state = listener['state']
    now = datetime.utcnow()
    locked = output_feed.login_failures.locked_out()
    set_port = public_listener.public_port(cfg)
    switched = public_listener.service_public(cfg, public_listener.SERVICE_OUTPUT_FEED)
    serving = switched and state == public_listener.STATE_SERVING
    if not switched:
        say = PUBLIC_NOT_SWITCHED if set_port or state != public_listener.STATE_OFF else PUBLIC_UNSET
    elif serving:
        say = PUBLIC_OPEN if url else PUBLIC_OPEN_NO_URL
    elif state == public_listener.STATE_FAILED:
        say = PUBLIC_FAILED
    elif state == public_listener.STATE_OFF:
        say = PUBLIC_WAITING if set_port else PUBLIC_NO_PORT
    else:
        raise ValueError(f'Unknown public port state "{state}"')
    return {
        'say': say, 'serving': serving, 'port': listener['port'] or set_port,
        'set_port': set_port, 'error': listener['error'], 'url': url,
        # What the Logins card copies as the server: outside people's address once the public
        # port is open and that address is set, else the one in the Connect card.
        'server': url if url and serving else connect_server,
        'suggested': public_listener.SUGGESTED_PUBLIC_PORT,
        'lockouts': [{'address': found.address, 'until': _until(found.until, now, tz, h24),
                      'words': lockout_words(found)} for found in locked[:LOCKOUTS_SHOWN]],
        'lockouts_more': max(0, len(locked) - LOCKOUTS_SHOWN),
        'lockout_steps': steps_words(output_feed.login_failures.steps),
        'lockout_forget': length_words(output_feed.login_failures.forget),
        'lockout_tries': output_feed.LOGIN_MAX_FAILURES,
        'alarm': _login_alarm(tz, h24),
        'proxy': _public_proxy(),
    }


#: Locked-out addresses the Logins card lists, soonest to end first. The tracker can hold
#: auth.MAX_TRACKED_IPS of them under a flood, and the card says how many it left out.
LOCKOUTS_SHOWN = 20


def _until(when, now, tz, h24) -> str:
    """'9:40 PM', or '9:40 PM tomorrow' when a lockout ends on another day."""
    clock = format_local(when, 'clock', tz=tz, h24=h24)
    day = day_label(when, now, tz)
    return clock if day == 'Today' else f'{clock} {day.lower() if day == "Tomorrow" else day}'


def _login_alarm(tz, h24) -> dict:
    """The wrong-login alarm for the Logins card (auth.FailureTracker.alarm): going on now, or
    when it last was. Memory only."""
    alarm = output_feed.login_failures.alarm()
    return {
        'active': alarm['active'], 'count': alarm['count'], 'addresses': alarm['addresses'],
        'peak': alarm['peak'], 'per_minute': output_feed.LOGIN_ALARM_PER_MINUTE,
        'first': format_local(alarm['first'], 'clock', tz=tz, h24=h24) if alarm['first'] else '',
        'last': format_local(alarm['last'], 'clock', tz=tz, h24=h24) if alarm['last'] else '',
    }


def _public_proxy() -> dict:
    """Whose word the public port takes for a player's address, and who it last heard from
    (app/proxy_trust.py): 'say' is one of PUBLIC_PROXY_*. Memory only."""
    policy = proxy_trust.wired(current_app)
    seen = proxy_trust.seen(proxy_trust.PORT_PUBLIC)
    if not policy.public:
        say = PUBLIC_PROXY_OFF
    elif policy.networks:
        say = PUBLIC_PROXY_LISTED
    else:
        say = PUBLIC_PROXY_ANY
    return {'say': say, 'listed': len(policy.networks), 'believed': seen['believed_peer'],
            'direct': seen['direct_peer'], 'ignored': seen['ignored_recent']}


def seen_sessions(fcfg: dict, state: str) -> list:
    """The live plays ChannelBin can see while the output is on: in redirect mode its own
    pictures, a sports channel's waiting screen and an Up next channel, its own stream there too
    (dev/changelog/1534, 1614), and every play on a login not sent straight to the provider, which
    is always relayed (dev/changelog/1760, 1781)."""
    if state != STATE_ON:
        return []
    mode = output_feed.mode_of(fcfg)
    return [s for s in output_feed.live_sessions() if output_feed.seen_in_mode(s, mode)]


class RowFacts:
    """What a page says about each feed row of a catalog() build: where a play would come from,
    why one would not start, its switch and its Preview, and how many players watch it. The IPTV
    Output page and the Channels on the IPTV output pages (app/output_arrangement_view.py) both
    read it, so the two can never say different things about one channel (DESIGN-output-feed.md
    16.10). A fixed number of queries for the whole build: the accounts, the blocked accounts,
    the sports channels' games and the picture-in-picture channels' pictures."""

    def __init__(self, cfg: dict, rows: list, sessions: list, now=None):
        from .channel_groups import blocked_account_ids_now
        self.fcfg = output_feed.feed_config(cfg)
        self.now = now or datetime.utcnow()
        self.tz, self.h24 = get_display_tz(), is_24h()
        self.accounts = {a.id: a for a in Account.query.all()}
        self.window = output_feed.sports_window(self.fcfg)
        self.blocked = blocked_account_ids_now()
        self.allowed = output_feed.allowed_account_ids(self.fcfg)
        self.sports, _carrying = _sports_programs(rows, self.now, output_feed.guide_days(self.fcfg),
                                                      self.window[1], blocked=self.blocked, allowed=self.allowed)
        self.channel_url = None
        self.watching = {}
        for s in sessions:
            self.watching[s.feed_id] = self.watching.get(s.feed_id, 0) + 1
        self.pip_rows = list({r.row.row.id: r.row.row for r in rows if r.kind == output_feed.KIND_PIP}.values())
        self.described = (pip_channels.describe(
            self.pip_rows, self.now,
            guide=[r for r in rows if r.kind in (output_feed.KIND_CHANNEL, output_feed.KIND_GROUP)],
            after=self.window[1]) if self.pip_rows else {})

    def view(self, row) -> dict:
        """_row_view() of one of the build's rows."""
        if self.channel_url is None:
            self.channel_url = channel_url_maker()
        return _row_view(row, self.accounts, self.blocked, self.allowed, self.sports,
                         self.watching, self.now, self.tz, self.h24, self.window, self.fcfg, self.described,
                         self.channel_url)


def watching_rows(cfg: dict) -> list:
    """Watching now's rows for a page that shows them without the rest of this one (Home): the
    IPTV Output page's own _watching() answer, so the two cards can never say different things;
    the top bar's IPTV output list draws them too (/api/iptv-output/watching). No catalog read
    while nobody is watching; with someone watching, the reads page_context() makes for the same
    card. A play needs a login, so the live plays are asked for whenever the output is on, with
    no login count of their own (dashboard.current_feed_watching asks the same, on every nav
    poll)."""
    fcfg = output_feed.feed_config(cfg)
    if not output_feed.is_enabled(fcfg):
        return []
    sessions = seen_sessions(fcfg, STATE_ON)
    if not sessions:
        return []
    rows = output_feed.catalog(cfg, everything=True)
    facts = RowFacts(cfg, rows, sessions)
    return _watching(sessions, {r.feed_id: r for r in rows}, facts.accounts, facts.sports,
                     facts.now, facts.tz, facts.h24, facts.window, facts.described)


def page_context(cfg: dict, host_url: str, args, proxy: str = '') -> dict:
    """Everything templates/iptv_output.html draws. `host_url` is the address the page was
    opened on, used only when ChannelBin's own address is not set; `proxy` is proxy_state()."""
    fcfg = output_feed.feed_config(cfg)
    state = feed_state(fcfg, output_feed.has_login())
    mode = output_feed.mode_of(fcfg)
    redirect = mode == output_feed.MODE_REDIRECT
    rows = output_feed.catalog(cfg, everything=True)
    by_feed = {r.feed_id: r for r in rows}
    sessions = seen_sessions(fcfg, state)
    facts = RowFacts(cfg, rows, sessions)
    now, tz, h24 = facts.now, facts.tz, facts.h24
    accounts, sports, window, described = facts.accounts, facts.sports, facts.window, facts.described
    pip_rows = facts.pip_rows
    tv_app = player_app.current()
    tvs = player_api.devices_view(output_feed.live_sessions() if state == STATE_ON else [], now, tz, h24,
                                  newest=tv_app)
    tvs_on = Counter(tv['login_id'] for tv in tvs)
    from .output_arrangement_view import channel_counts
    where = address(cfg, host_url)
    max_viewers = int(fcfg.get('max_viewers') or 1)
    logins = _logins(output_feed.live_sessions() if state == STATE_ON else [], rows, accounts,
                     now, tz, h24)
    connect = _connect(logins, where['base'])
    watching = _watching(sessions, by_feed, accounts, sports, now, tz, h24, window, described)
    public = _public(cfg, connect['server'], tz, h24)
    # The public port relays every play on it, whatever the mode (dev/changelog/1761).
    public_relays = public['serving'] and mode != output_feed.MODE_PROXY
    return {
        'state': state, 'is_on': state == STATE_ON, 'is_off': state == STATE_OFF,
        'needs_login': state == STATE_SETUP, 'mode': mode, 'redirect': redirect,
        'mixed': mode == output_feed.MODE_MIXED,
        # A login not sent straight to the provider is relayed in every mode, so with one there
        # is always something the relay's settings and counts apply to (dev/changelog/1760, 1781).
        'relays_some': (output_feed.relays_some(fcfg) or public_relays
                        or any(not login['provider_direct'] for login in logins)),
        'redirects_some': output_feed.redirects_some(fcfg),
        'dormant': state != STATE_ON, 'mask': MASK_SENTINEL, 'bounds': output_feed.SETTING_BOUNDS,
        'address': where, 'proxy': proxy,
        'address_notice': {'hidden': where['state'] == ADDRESS_UNSET and address_notice_hidden(),
                           'pref': ADDRESS_NOTICE_PREF, 'version': ADDRESS_NOTICE_VERSION},
        'connect': connect,
        'public': public,
        'logins': logins,
        # The TVs card (app/player_api.py): its switch, and the TVs paired so far.
        'tv_api_on': player_api.switched_on(cfg),
        # How a TV in another house reaches it (the public port, dev/changelog/2307).
        'tv_outside': _tv_outside(cfg),
        # With the username: two logins may share a name.
        'tv_logins': [{'id': login['id'], 'name': player_api.login_words(login['name'], login['username'])}
                      for login in logins],
        'tv_name_max': player_api.NAME_MAX,
        'tvs': tvs,
        # The Messages row: the newest one, and what its form offers (app/player_messages.py). Only
        # a login that is on and has a TV can be sent one.
        'tv_message': next(iter(player_messages.history(now, tz, h24, limit=1)), None),
        'tv_message_form': {
            'max': player_messages.TEXT_MAX,
            'keeps': [{'code': code, 'label': label} for code, (label, _lasts) in player_messages.KEEPS.items()],
            'logins': [{'id': login['id'], 'name': player_api.login_words(login['name'], login['username']),
                        'tvs': tvs_on[login['id']]} for login in logins if login['on'] and tvs_on[login['id']]]},
        'tv_app': {'version': tv_app.version,
                   'uploaded': format_local(tv_app.uploaded_at, 'date', tz=tz, h24=h24)} if tv_app else None,
        'login_password': output_feed.generated_password(),
        'guest_keeps': SET_KEEP_OPTIONS,
        'login_streams': output_feed.MAX_STREAMS_BOUNDS,
        'password_slot': PASSWORD_SLOT,
        # Counted the way Channels on the IPTV output counts them, so the two pages agree.
        'counts': channel_counts(rows, {r.feed_id: facts.view(r) for r in rows},
                                 failing_below=failing_threshold(cfg)),
        'tab': args.get('tab') if args.get('tab') in TABS else TAB_OVERVIEW,
        'changed_paths': {p for p in changed_from_default(cfg) if p.startswith('integrations.output_feed.')},
        **watching_card(watching),
        'pips': _pip_card(rows, described, facts.watching),
        'pip_gpu_why': pip_engine.gpu_notice(cfg) if pip_rows else '',
        'pip_boot': {'boxes': pip_boxes(), 'corners': pip_channels.CORNER_WORDS, 'sizes': pip_channels.SIZE_WORDS,
                     'name_max': pip_channels.NAME_MAX, 'query_max': pip_channels.QUERY_MAX},
        'at_limit': sum(1 for s in sessions if s.counted) >= max_viewers,
        'max_viewers': max_viewers,
        'recent': _recent(args, mode, by_feed, accounts, now, tz, h24),
        'accounts': _accounts(rows, sessions, accounts, cfg, fcfg),
        'feedcfg': fcfg,
        'sports_logos': output_feed.sports_logos_on(fcfg),
        'up_next_results': fcfg.get('up_next_results') is True,
        'rewind': rewind_card(fcfg),
        'commercials': commercials_card(fcfg),
        'modes': MODE_LABELS,
        'mode_help': (MODE_HELP[mode] + (LOGIN_MODE_NOTE if output_feed.redirects_some(fcfg) else '')
                      + (PUBLIC_MODE_NOTE if public_relays else '')),
    }


def messages_view(limit=None) -> list:
    """player_messages.history() on the display clock."""
    return player_messages.history(datetime.utcnow(), get_display_tz(), is_24h(), limit)


def head_context(cfg: dict, listed: int) -> dict:
    """What the page's header and tab strip draw on a tab that is a page of its own (Channels,
    templates/iptv_output_arrange.html, design/standard.md 4.5): the output's state for the On
    chip, and each tab's count as page_context() gives it, in three counting queries rather
    than the whole page's build. `listed` is the Channels tab's count, which the caller has."""
    fcfg = output_feed.feed_config(cfg)
    state = feed_state(fcfg, output_feed.has_login())
    since = datetime.utcnow() - timedelta(days=output_feed.PLAY_LOG_DAYS)
    return {'is_on': state == STATE_ON, 'is_off': state == STATE_OFF, 'play_days': output_feed.PLAY_LOG_DAYS,
            'tab_n': {'logins': OutputFeedLogin.query.count(), 'listed': listed,
                      'pips': PipChannel.query.count(),
                      'plays': OutputFeedPlay.query.filter(OutputFeedPlay.at >= since).count()}}
