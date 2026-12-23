"""What the Accounts pages draw from app/account_stats.py (dev/changelog/1029).

`account_stats` answers "what are the numbers"; this module answers "what does the page
show", so any page that carries the stats makes ONE call - `section_context()` - and
renders the macros in `templates/_account_stats.html`. The window pick, the catch-up
check, the three readers, the pie geometry, the chart columns and every tooltip's wording
live here once, rather than in each route that shows them.

Nothing here reads config or the disk: `cfg` comes in, and every reader is called once per
page for every account together. Home's chart is `home_chart()`.
"""
import json
import math
from datetime import timedelta

from . import account_stats, db
from .database import Account, AccountLogin, Login, Provider
from .fmt_utils import counted, fmt_duration

WINDOW_PREF_KEY = 'account_stats_window'

WINDOW_LABELS = {'7d': '7 days', '30d': '30 days', '90d': '90 days', 'all': 'All time'}
# How an empty chart finishes the sentence "Nothing was recorded ...".
_WINDOW_PHRASES = {'7d': 'in the last 7 days', '30d': 'in the last 30 days',
                   '90d': 'in the last 90 days', 'all': 'yet'}

# Every number's definition, in one place so the list row, the comparison and the Usage
# card cannot word one number two ways. `&#10;` is the tooltip line break.
TIPS = {
    # "Through this account" and not "on its channels" (dev/changelog/2028): a stream is
    # counted on the account whose login carried it, which for a channel of an account that
    # streams on another account's login is not the channel's own.
    'capture': ("Recorded time.&#10;Hours of capture through this account: the wall clock "
                "of every segment recorded on one of its connections, added up. A channel "
                "that streams on another account's login counts on that account. A recording "
                "that failed over between accounts credits each account only the part it "
                "captured. Capture time, not the length of the finished video."),
    'recordings': ('Recordings.&#10;Recordings that captured at least one segment through '
                   'this account. A recording that used two accounts counts for both.'),
    'stalls': ("Stalls during capture.&#10;Times a recording streaming through this account "
               "stopped receiving data and had to be restarted."),
    'failovers': ("Failed away from.&#10;Times a recording streaming through this account "
                  "had to leave its channel mid-recording: the feed died, kept stalling, "
                  "served the provider's offline placeholder, or delivered faster than real "
                  "time."),
    'passed': ("Health checks passed.&#10;Health checks run through this account that "
               "completed. Cancelled checks are not counted either way."),
    'failed': ("Health checks failed.&#10;Health checks run through this account that "
               "failed. Cancelled checks are not counted either way - a cancelled check says "
               "nothing about the channel."),
    'rate': 'Pass rate.&#10;Passed as a share of passed plus failed. Blank when no check ran.',
    # Says what cannot be counted, since a play a player watched for an hour that adds
    # nothing here would otherwise be a number nobody could explain (dev/changelog/1676).
    'output': ("Streamed to IPTV players.&#10;Time this account's connection spent playing "
               "a channel for an IPTV player through the IPTV output, or for its preview in "
               "ChannelBin. A play that moved between accounts credits each account only its "
               "part. Not counted: a waiting screen or Up next picture, which use no "
               "connection; a player sent straight to the provider (redirect mode), since "
               "ChannelBin never sees that play end; a play still running when ChannelBin "
               "stopped; and plays from before ChannelBin kept this number. Plays are kept 30 "
               "days, so a change of display timezone, which recounts every number, recounts "
               "this one from the last 30 days."),
    # Both say the automatic TV Guide health check is not counted, because a first-time
    # user read "In a group 0" for a channel that group held (dev/changelog/1271). It is a
    # health check over the guide, not a group anyone records from, and In the TV Guide
    # already counts the channels it holds.
    'in_group': ('In your merged channels.&#10;Channels of this account that belong to at least one '
                 'merged channel you made. Each channel counts once however many of them it is '
                 'in. The TV Guide health check, which ChannelBin keeps by itself, is not '
                 'counted - In the TV Guide counts those channels.'),
    'rec_enabled': ("Recording in merged channels.&#10;This account's places in merged channels "
                    "with Recording on, i.e. feeds a merged channel may actually record from. Counts "
                    "places, so one channel in two merged channels counts twice. A channel "
                    "recorded from its own guide row is not counted here: only a merged channel can "
                    "move a recording to another feed."),
    'guide': ("In the TV Guide.&#10;Channels whose listings reach your TV Guide - their own "
              "row, or through a merged channel's row."),
    'epg': ('With EPG.&#10;Channels with an EPG id that has a program showing in the next 24 '
            'hours.'),
    'bands': ("Tested channels by health band.&#10;Of this account's channels that have ever "
              "been scored, how many sit in each band right now. Untested channels are not "
              "shown - no measurement is not a bad measurement."),
    'avg': ("Average health score.&#10;The mean lifetime health score of this account's "
            "tested channels."),
}

# The account page shows Recorded time and Recordings twice - all time on the Content card,
# windowed on the Usage card - so each says which it is, or two different numbers under one
# name on one page would be unexplainable.
ALL_TIME_NOTE = '&#10;&#10;All time, whatever window the Usage card is showing.'
WINDOW_NOTE = '&#10;&#10;Covers the window chosen at the top of this card.'


def rows_tip(total):
    return (f'Guide rows it can feed.&#10;Guide rows this account has a recording-enabled '
            f'channel in, plus its own single-channel rows, out of all {total:,} guide rows. '
            f'A fact about reach, not a verdict.')


def failing_tip(cfg):
    from . import health_bands
    from .channel_groups import DEFAULT_FAILING_STREAK_THRESHOLD
    threshold = health_bands.failing_threshold(cfg)
    streak = cfg.get('channel_testing', {}).get('failing_streak_threshold',
                                                DEFAULT_FAILING_STREAK_THRESHOLD)
    rules = []
    if threshold is not None:
        rules.append(f'in the failing band (below {threshold})')
    if streak > 0:
        rules.append(f'on a losing streak of {streak} or more health checks in a row')
    if not rules:
        return ('Failing right now.&#10;Nothing counts as failing: no failing band is set '
                'and the losing-streak rule is off.')
    return ("Failing right now.&#10;Tested channels of this account that currently count as "
            f"failing: {', or '.join(rules)}.")


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------

def stored_window():
    """The saved window, or DEFAULT_WINDOW. A stored value that is not a window (hand-edited,
    or from a version with other windows) falls back rather than failing the page."""
    from .database import UserPref
    pref = db.session.get(UserPref, WINDOW_PREF_KEY)
    try:
        value = json.loads(pref.value) if pref and pref.value else None
    except ValueError:
        value = None
    return value if value in account_stats.WINDOWS else account_stats.DEFAULT_WINDOW


def resolve_window(arg):
    """The window a page shows: `?w=` when given, else the saved one. An unknown `?w=` raises
    ValueError - the route answers it with a 400, never a silent fallback."""
    if arg is None or arg == '':
        return stored_window()
    if arg not in account_stats.WINDOWS:
        raise ValueError(f'unknown window {arg!r}')
    return arg


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def fmt_capture(seconds):
    return fmt_duration(seconds) if seconds else '0m'


def fmt_hours(seconds):
    """A chart's capture total. Under an hour it is a duration, since a tenth of an hour is
    six minutes and a 2-minute recording drew a full bar labeled "0.0 h"
    (dev/changelog/1291)."""
    if not seconds:
        return '0 h'
    if seconds < 3600:
        return fmt_capture(seconds)
    return f'{seconds / 3600:.1f} h'


def fmt_count(n):
    return f'{int(n or 0):,}'


def _share(value, total):
    if not value:
        return ''
    pct = 100 * value / total
    return '<1%' if pct < 1 else f'{round(pct)}%'


# ---------------------------------------------------------------------------
# Pies
# ---------------------------------------------------------------------------

_PIE_R = 25
_PIE_C = 2 * math.pi * _PIE_R
# The surface-colored gap between two slices, in circumference units of the 100-unit box.
_PIE_GAP = 0.9


def pie(title, scope, accounts, values, fmt, empty):
    """One part-of-the-whole card: SVG arcs in account colors plus the legend that labels
    every slice directly (name, number, share), so color is never the only encoding."""
    total = sum(values.get(a.id, 0) for a in accounts)
    parts = [{'name': a.name, 'color': a.color, 'value': values.get(a.id, 0),
              'text': fmt(values.get(a.id, 0)), 'share': _share(values.get(a.id, 0), total)}
             for a in accounts]
    arcs = []
    if total:
        live = [p for p in parts if p['value']]
        gap = _PIE_GAP if len(live) > 1 else 0
        offset = 0.0
        for p in live:
            length = p['value'] / total * _PIE_C
            arcs.append({'color': p['color'], 'dash': f'{max(0.1, length - gap):.2f} {_PIE_C:.2f}',
                         'offset': f'{-offset:.2f}',
                         'tip': f"{p['name']}&#10;{title}: {p['text']} ({p['share']} of {fmt(total)})"})
            offset += length
    return {'title': title, 'scope': scope, 'parts': parts, 'arcs': arcs, 'total': total,
            'total_text': fmt(total), 'empty': empty}


# ---------------------------------------------------------------------------
# Trend columns
# ---------------------------------------------------------------------------

def _week_range(start):
    """'Oct 18-24', or 'Sep 28-Oct 4' across a month end."""
    end = start + timedelta(days=6)
    if end.month == start.month:
        return f'{start:%b} {start.day}-{end.day}'
    return f'{start:%b} {start.day}-{end:%b} {end.day}'


def _bucket_labels(unit, start, ranged=False):
    """(axis label, tooltip title) for a bucket starting on `start`. `ranged` spells a week's
    axis label as its whole range, for a chart with room for it: a lone bar labeled "Oct 18"
    read as a wrong date rather than the week starting then (dev/changelog/1272)."""
    if unit == 'day':
        short = f'{start:%b} {start.day}'
        return short, short
    if unit == 'week':
        span = _week_range(start)
        return (span if ranged else f'{start:%b} {start.day}'), f'Week of {span}'
    if unit == 'month':
        return f'{start:%b}', f'{start:%b} {start.year}'
    if unit == 'quarter':
        q = (start.month - 1) // 3 + 1
        return f'Q{q} {start.year % 100:02d}', f'Q{q} {start.year}'
    if unit == 'year':
        return str(start.year), str(start.year)
    raise ValueError(f'unknown trend unit {unit!r}')


# At most this many axis labels; past it every Nth is shown (and always the last).
_AXIS_LABELS = 8
# A week's range ('Sep 28-Oct 4') fits under its column on a phone-width card only when
# there are this few columns; past it the axis keeps the shorter start date.
_RANGED_WEEK_COLUMNS = 4


def columns(trend, layers, fmt, empty, labels=None, keep_zero=False):
    """A stacked column chart as plain data for the template.

    `layers` stack bottom-up: [{'name', 'color' or 'cls', 'values': [per bucket],
    'detail': [per bucket] or None}]. Heights are percentages of the tallest column. A
    bucket that measured nothing is drawn as a stub (`zero`), so it reads as "nothing", not
    as a gap. Each column's breakdown rides in `tips` for the page's HTML tooltip - there
    is no legend under the chart.

    `labels` is (axis label, tooltip title) per bucket, in place of the unit's own.
    `keep_zero` draws a chart in which nothing was measured as stubs with no peak, instead
    of the `empty` sentence, for charts that share one day axis (Home)."""
    buckets = trend['buckets']
    totals = [sum(layer['values'][i] for layer in layers) for i in range(len(buckets))]
    peak = max(totals, default=0)
    if not peak and not keep_zero:
        return {'empty': empty}
    n = len(buckets)
    step = 1 if n <= _AXIS_LABELS else math.ceil(n / _AXIS_LABELS)
    # The last column is always labeled. When it is not on a step, the stepped label before
    # it is under a step away and would run into it (dev/changelog/2255), so it gives way.
    labeled = list(range(0, n, step))
    if labeled and labeled[-1] != n - 1:
        labeled[-1] = n - 1
    # A portrait phone keeps every other label, counted back from the last.
    narrow_hidden = {i for k, i in enumerate(labeled) if (len(labeled) - 1 - k) % 2}
    labeled = set(labeled)
    cols, axis, tips = [], [], []
    for i, bucket in enumerate(buckets):
        short, title = labels[i] if labels else _bucket_labels(
            trend['unit'], bucket['start'], ranged=n <= _RANGED_WEEK_COLUMNS)
        segs = [{'cls': layer.get('cls'), 'color': layer.get('color'),
                 'pct': f"{100 * layer['values'][i] / peak:.2f}"}
                for layer in layers if layer['values'][i]]
        cols.append({'segs': segs, 'zero': not totals[i]})
        axis.append(short if i in labeled else '')
        rows = [{'color': layer.get('color') or f"var(--{layer['cls']})", 'name': layer['name'],
                 'value': fmt(layer['values'][i]),
                 'detail': layer['detail'][i] if layer.get('detail') else ''}
                for layer in layers if layer['values'][i]]
        tips.append({'title': title, 'rows': rows,
                     'total': fmt(totals[i]) if len(rows) > 1 else None})
    return {'cols': cols, 'axis': axis, 'axis_wide_only': sorted(narrow_hidden),
            'peak': fmt(peak) if peak else '',
            'tips': json.dumps(tips),
            'unit': trend['unit']}


def _series(trend, account_id, column):
    return [b['values'][account_id][column] for b in trend['buckets']]


# ---------------------------------------------------------------------------
# The one call a page makes
# ---------------------------------------------------------------------------

def rows_context(cfg, accounts):
    """What a page needs to draw the account ROWS' second line, and nothing more.

    Home shows `row_compact` on each of its account rows but none of the windowed
    section, so it takes this instead of `section_context()` below: the ledger readers
    (`windowed_stats`, `trend`) answer a question that page does not ask, and their queries
    would be paid for on the app's landing page on every load (dev/changelog/1063).

    Deliberately does NOT run the catch-up fold. `current_stats` reads the live tables, not
    the ledger, so nothing here needs it - and folding would mean a COMMIT on the most-
    visited page in the app. `/accounts`, the account page and the scheduled job all keep
    the ledger current for the surfaces that actually read it.

    Takes the accounts rather than loading them, because with no commit there is no session
    expiry to sequence around - the caller may load them whenever it likes. `section_context`
    cannot make that offer and says why in its own docstring."""
    ids = [a.id for a in accounts]
    current = account_stats.current_stats(ids, cfg)
    return {
        'current': current,
        'tips': TIPS,
        'rows_tip': rows_tip(next(iter(current.values()))['guide_rows_total'] if current else 0),
        'failing_tip': failing_tip(cfg),
    }


def section_context(window, cfg, app, account_ids=None):
    """Everything the stats macros render, for every account, oldest first - the order the
    Accounts list shows them in, and `ctx['accounts']` is the list a page should render.
    `account_ids` narrows it: the account page passes its own id and gets the one-account
    rendering, the same Usage card a one-account /accounts draws.

    `window` must already be resolved (`resolve_window`). Runs the catch-up check, then
    each reader once for all the accounts together. `current` is also what the list rows'
    second line reads, so a page that shows both pays for current_stats once.

    **Call it before the page loads anything else from the session.** The catch-up fold
    commits, and a commit expires every row already loaded, so rows fetched earlier would
    each be re-read one query at a time when the template touches them - an N+1 that
    tests/test_scaling_pages.py caught on /accounts. That is also why this loads the
    accounts itself rather than taking them."""
    notice = account_stats.ensure_fresh(app)
    query = Account.query
    if account_ids is not None:
        query = query.filter(Account.id.in_(account_ids))
    accounts = query.order_by(Account.created_at).all()
    ids = [a.id for a in accounts]
    today = account_stats.today_local()
    windowed = account_stats.windowed_stats(ids, window, today)
    trend = account_stats.trend(ids, window, today)
    current = account_stats.current_stats(ids, cfg)
    phrase = _WINDOW_PHRASES[window]
    rows_total = next(iter(current.values()))['guide_rows_total'] if current else 0

    ctx = {
        'window': window,
        'windows': [(key, WINDOW_LABELS[key]) for key in account_stats.WINDOWS],
        'window_label': WINDOW_LABELS[window],
        'notice': notice,
        'accounts': accounts,
        'windowed': windowed,
        'current': current,
        'single': len(accounts) == 1,
        'tips': TIPS,
        'window_note': WINDOW_NOTE,
        'rows_tip': rows_tip(rows_total),
        'failing_tip': failing_tip(cfg),
        'show_output': _show_output(cfg, ids, window, windowed),
    }
    if not accounts:
        return ctx
    shared = _shared_logins()
    ctx['carrier_notice'] = ' '.join(filter(None, (
        _carrier_notice(ids, window, today, shared),
        _lineup_notice(accounts, window, today)))) or None
    ctx['provider_totals'] = _provider_totals(accounts, windowed, window, today)

    if len(accounts) == 1:
        a = accounts[0]
        by_login = account_stats.login_windowed_stats(ids, window, today)[a.id]
        # Worth a table only when there is more than one login to tell apart.
        ctx['logins'] = by_login if len(by_login) > 1 or (
            by_login and shared['held'].get(a.id, 0) > 1) else []
        checks = columns(trend, [
            {'name': 'Passed', 'cls': 'ok', 'values': _series(trend, a.id, 'checks_passed')},
            {'name': 'Failed', 'cls': 'bad', 'values': _series(trend, a.id, 'checks_failed')},
        ], fmt_count, _checks_empty_single(a.id, window, current, today, phrase))
        ctx['charts'] = {
            'capture': columns(trend, [{'name': a.name, 'color': 'var(--accent)',
                                        'values': _series(trend, a.id, 'capture_seconds')}],
                               fmt_hours, f'Nothing was recorded {phrase}.'),
            'checks': checks,
        }
        return ctx

    ctx['totals'] = _sum_totals([windowed[a.id] for a in accounts])

    scope = 'all time' if window == 'all' else f'last {WINDOW_LABELS[window]}'
    ctx['pies'] = [
        pie('Recorded time', scope, accounts,
            {a.id: windowed[a.id]['capture_seconds'] for a in accounts}, fmt_capture,
            f'Nothing was recorded {phrase}.'),
        pie('Health checks passed', scope, accounts,
            {a.id: windowed[a.id]['checks_passed'] for a in accounts}, fmt_count,
            f'No health check passed {phrase}.'),
        pie('In the TV Guide', 'now', accounts,
            {a.id: current[a.id]['guide_channels'] for a in accounts}, fmt_count,
            'No channel is in the TV Guide yet.'),
        pie('In your merged channels', 'now', accounts,
            {a.id: current[a.id]['in_group'] for a in accounts}, fmt_count,
            'No channel is in a merged channel you made yet.'),
    ]

    def checks_detail(aid):
        passed = _series(trend, aid, 'checks_passed')
        failed = _series(trend, aid, 'checks_failed')
        return [f'{p:,} passed, {f:,} failed' for p, f in zip(passed, failed)]

    ctx['charts'] = {
        'capture': columns(trend, [{'name': a.name, 'color': a.color,
                                    'values': _series(trend, a.id, 'capture_seconds')}
                                   for a in accounts],
                           fmt_hours, f'Nothing was recorded {phrase}.'),
        'checks': columns(trend, [{'name': a.name, 'color': a.color,
                                   'values': [p + f for p, f in zip(
                                       _series(trend, a.id, 'checks_passed'),
                                       _series(trend, a.id, 'checks_failed'))],
                                   'detail': checks_detail(a.id)}
                                  for a in accounts],
                          fmt_count, f'No health checks {phrase}.'),
    }
    return ctx


_TOTAL_COLUMNS = ('capture_seconds', 'output_seconds', 'recordings', 'stalls',
                  'failovers_away', 'checks_passed', 'checks_failed')


def _sum_totals(rows):
    totals = {c: sum(r[c] for r in rows) for c in _TOTAL_COLUMNS}
    checked = totals['checks_passed'] + totals['checks_failed']
    totals['pass_rate'] = totals['checks_passed'] / checked if checked else None
    return totals


def _provider_totals(accounts, windowed, window, today):
    """[{'name', 'count', 'totals'}, ...] - the windowed numbers of each provider that has two
    or more accounts, every one of its accounts added up, for the providers of the accounts
    shown. Summed here and stored nowhere (DESIGN-provider-lineups.md 6.2). A one-account
    page reads its provider's other accounts in one more query; a list already holds them."""
    provider_ids = {a.provider_id for a in accounts if a.provider_id is not None}
    if not provider_ids:
        return []
    members = {}
    for account_id, provider_id in (db.session.query(Account.id, Account.provider_id)
                                    .filter(Account.provider_id.in_(provider_ids)).all()):
        members.setdefault(provider_id, []).append(account_id)
    members = {pid: ids for pid, ids in members.items() if len(ids) > 1}
    if not members:
        return []
    missing = {aid for ids in members.values() for aid in ids} - set(windowed)
    if missing:
        windowed = {**windowed, **account_stats.windowed_stats(sorted(missing), window, today)}
    names = dict(db.session.query(Provider.id, Provider.name)
                 .filter(Provider.id.in_(members)).all())
    return [{'name': names.get(pid, f'provider {pid}'), 'count': len(ids),
             'totals': _sum_totals([windowed[aid] for aid in ids])}
            for pid, ids in sorted(members.items(), key=lambda kv: names.get(kv[0], '').lower())]


def _shared_logins():
    """{'held': {account_id: logins it holds}, 'borrowed': {account_id: {home account ids}}}
    from one read of the login lists: `borrowed` names, for each account holding a login whose
    home is another account, the accounts whose logins it streams through."""
    held, borrowed = {}, {}
    for account_id, home in (db.session.query(AccountLogin.account_id, Login.home_account_id)
                             .join(Login, Login.id == AccountLogin.login_id).all()):
        held[account_id] = held.get(account_id, 0) + 1
        if home is not None and home != account_id:
            borrowed.setdefault(account_id, set()).add(home)
    return {'held': held, 'borrowed': borrowed}


def _carrier_notice(ids, window, today, shared):
    """The one sentence the usage section owes while its window reaches back past the day
    streams began to be counted on the subscription that carried them
    (DESIGN-provider-lineups.md 6.3), or None: for the accounts shown that stream through
    another account's login, and the ones whose logins they use. Nothing is split after the
    fact, so the sentence says where the earlier time sits."""
    shown = set(ids)
    lists = sorted(aid for aid, homes in shared['borrowed'].items()
                   if aid in shown or homes & shown)
    if not lists:
        return None
    since = account_stats.carrier_since()
    first, _last = account_stats.window_bounds(window, today)
    if since is not None and first is not None and first >= since.isoformat():
        return None
    from .fmt_utils import join_labels
    from .tz_utils import full_date_label
    names = dict(db.session.query(Account.id, Account.name).filter(Account.id.in_(lists)).all())
    who = join_labels([names[aid] for aid in lists if aid in names])
    if not who:
        return None
    one = len(lists) == 1
    counted_on = who if one else 'each of them'
    carried = 'the account whose login carried it'
    if since is None:
        return (f"So far, time on {who}'s channels has been counted on {counted_on} and not "
                f'on {carried}. That changes with the next stream.')
    return (f"Before {full_date_label(since)}, time on {who}'s channels was counted on "
            f'{counted_on} and not on {carried}.')


def _lineup_notice(accounts, window, today):
    """The sentence the section owes while its window reaches into the days a lineup of one of
    these accounts' providers was an account: what was counted on it is on none of them."""
    provider_ids = {a.provider_id for a in accounts if a.provider_id is not None}
    if not provider_ids:
        return None
    from .database import ProviderLineup
    names = dict(db.session.query(ProviderLineup.id, ProviderLineup.name).filter(
        ProviderLineup.owner_provider_id.in_(provider_ids)).order_by(ProviderLineup.id).all())
    first, _last = account_stats.window_bounds(window, today)
    held = {lid: t for lid, t in account_stats.lineup_totals(names).items()
            if first is None or t['last'] >= first}
    if not held:
        return None
    from .fmt_utils import join_labels, plural
    from .tz_utils import full_date_label
    who = join_labels([f'"{names[lid]}"' for lid in names if lid in held])
    until = full_date_label(max(t['last'] for t in held.values()))
    return (f'What was recorded, checked and watched up to {until} on {who}, '
            + plural(len(held), 'an account that is a lineup now', 'accounts that are lineups now')
            + f', is not in these numbers. It is on the {plural(len(held), "lineup")}\'s Activity tab.')


def _show_output(cfg, ids, window, windowed):
    """Whether the stats carry Streamed to IPTV players: while the output is on, and after
    it is turned off for as long as any of the accounts shown has time on it - so an account
    page reads its own account. An install that never used the output gets no column of
    zeros, and the column does not come and go with the window."""
    from .output_feed import feed_config, is_enabled
    if is_enabled(feed_config(cfg)):
        return True
    if window == 'all':
        return any(w['output_seconds'] for w in windowed.values())
    return account_stats.ever_streamed(ids)


# ---------------------------------------------------------------------------
# Home's chart
# ---------------------------------------------------------------------------

HOME_CHART_DAYS = 14

# What each of Home's four totals counts, worded for every account together.
HOME_TIPS = {
    'recorded': ('Recorded time and recordings, every account together.&#10;The wall clock of '
                 'every segment captured, added up. A recording that used two accounts counts '
                 'once for each.'),
    'watched': ("Watched on the IPTV output.&#10;Time your accounts' connections spent playing "
                'a channel for an IPTV player, or for its preview in ChannelBin. Not counted: '
                'a waiting screen or Up next picture, a player sent straight to the provider '
                '(redirect mode), and a play still running.'),
    'checks': ('Health checks.&#10;Channel tests that worked and that failed. Cancelled tests '
               'are not counted either way.'),
    'stalls': 'Stalls.&#10;Times a recording stopped receiving data and had to be restarted.',
}


def home_chart(cfg):
    """Home's chart of the last HOME_CHART_DAYS days: every account together, a column a day,
    a row a number, and one day axis under the last.

    Reads the ledger as it stands and never folds it: a fold commits, and this is the app's
    landing page (dev/changelog/1063). The hourly job and the Accounts pages keep it filled;
    `notice` says when it is behind for a reason worth naming."""
    from .output_feed import feed_config, is_enabled
    today = account_stats.today_local()
    days = [today - timedelta(days=n) for n in range(HOME_CHART_DAYS - 1, -1, -1)]
    sums = account_stats.daily_totals(days[0], today)

    def series(column):
        return [sums.get(d.isoformat(), {}).get(column, 0) for d in days]

    capture, recordings = series('capture_seconds'), series('recordings')
    watched, stalls = series('output_seconds'), series('stalls')
    passed, failed = series('checks_passed'), series('checks_failed')

    names = ['Today' if d == today else f'{d:%b} {d.day}' for d in days]
    labels = [(name, name) for name in names]
    # Every other day, counted back from Today so the last label never crowds its neighbor.
    axis = [name if (len(names) - 1 - i) % 2 == 0 else '' for i, name in enumerate(names)]
    trend = {'unit': 'day', 'buckets': [{'start': d} for d in days]}

    def row(key, title, total, layers, fmt):
        chart = columns(trend, layers, fmt, '', labels=labels, keep_zero=True)
        chart['axis'] = []
        return {'key': key, 'title': title, 'total': total, 'tip': HOME_TIPS[key],
                'chart': chart}

    rows = [row('recorded', 'Recorded',
                f"{fmt_hours(sum(capture))} · {counted(int(sum(recordings)), 'recording')}",
                [{'name': 'Recorded', 'color': 'var(--live)', 'values': capture,
                  'detail': [counted(int(n), 'recording') for n in recordings]}], fmt_hours)]
    # As the account stats decide it: while the output is on, or while the days drawn hold
    # time on it, so an install that never used the output gets no row of zeros.
    if is_enabled(feed_config(cfg)) or any(watched):
        rows.append(row('watched', 'Watched on the IPTV output', fmt_hours(sum(watched)),
                        [{'name': 'Watched', 'color': 'var(--accent)', 'values': watched}],
                        fmt_hours))
    rows.append(row('checks', 'Health checks',
                    f'{fmt_count(sum(passed))} worked · {fmt_count(sum(failed))} failed',
                    [{'name': 'Worked', 'cls': 'ok', 'values': passed},
                     {'name': 'Failed', 'cls': 'bad', 'values': failed}], fmt_count))
    rows.append(row('stalls', 'Stalls', counted(int(sum(stalls)), 'stall'),
                    [{'name': 'Stalls', 'color': 'var(--warn)', 'values': stalls}], fmt_count))

    return {
        'rows': rows,
        'axis': axis,
        'empty': not any(map(any, (capture, recordings, watched, passed, failed, stalls))),
        'notice': account_stats.standing_notice(),
    }


def _checks_empty_single(account_id, window, current, today, phrase):
    """A never-tested account says so, rather than claiming a quiet week."""
    if current[account_id]['tested']:
        return f'No health checks {phrase}.'
    if window != 'all':
        ever = account_stats.windowed_stats([account_id], 'all', today)[account_id]
        if ever['checks_passed'] or ever['checks_failed']:
            return f'No health checks {phrase}.'
    return 'Never health checked.'

