"""The first-run setup steps: what a new install still needs, read from what is set up.

Four steps take an install from empty to its first recording - an account that has synced,
a machine set up to record, a channel in the TV Guide, a recording. The dashboard's banner
leads with the first one not done, in order, names any later step with a problem under it,
and goes away by itself once all four are done; the Get started page lists them with what
each is for, adds the optional steps worth doing next, explains the two kinds of search,
and hands off to the Readiness check. Design
record: `dev/mockups/44-first-run-setup.html`, `dev/changelog/1278`, `1279`, `1280`,
`1367`.

**Nothing here is ever stored.** A step is done because the thing exists right now, never
because a flag says it was done once: a stored "setup complete" goes stale the moment
someone deletes their only account, and this answer simply comes back. The one thing kept
in memory is the menu link's "N left", cached the way Readiness caches its own nav counts
and thrown away whenever a fact it was read from moves.

**The facts are Readiness's.** One `readiness.Context` and one evaluation over it answer
every question the steps ask, plus one recording count, so this card and the Readiness
check cannot disagree about the same fact. The account step deliberately does not take the
`account_sync` verdict, though: that one turns red whenever any account is overdue, and the
setup question is whether anything has synced at all. A stale sync on a working install is
Readiness's to report, not a reason for the setup banner to come back.
"""
import logging
import threading
from datetime import datetime

from . import examples, readiness
from .fmt_utils import first_line, join_labels, plural
from .tz_utils import ago

log = logging.getLogger(__name__)

#: The step is there now.
DONE = 'done'
#: Something is wrong that the user has to fix; the banner names it even when it does not
#: lead (see `_also`).
PROBLEM = 'problem'
#: Under way with nothing for the user to do (an account's first sync).
WAITING = 'waiting'
#: Not done, and nothing stands in its way.
TODO = 'todo'
#: Comes after an earlier step that is not done yet.
BLOCKED = 'blocked'

STEP_STATES = (DONE, PROBLEM, WAITING, TODO, BLOCKED)

#: What the banner's title starts with, per state it can lead with. DONE and BLOCKED are
#: absent on purpose: the banner never leads with either (see `_lead`).
LEAD_WORD = {PROBLEM: 'Needs you', WAITING: 'In progress', TODO: 'Next'}

#: How the Get started page draws a step, per state. TODO is two looks: the one core step
#: the user should do now is accented, every other TODO is plain (see `_display`).
DISPLAY = {DONE: 'done', PROBLEM: 'problem', WAITING: 'wait', BLOCKED: 'later'}
NOW = 'now'
PLAIN = 'todo'

#: The Readiness checks behind "Set up this machine to record": everything the Record and
#: Schedule capabilities need from the box itself, plus ffprobe, without which a recording
#: cannot be measured.
MACHINE_CHECKS = ('ffmpeg', 'ffprobe', 'storage_dvr', 'storage_space', 'db_write',
                  'scheduler', 'timezone')

#: The menu link's count is cached as long as Readiness's own nav counts, and keyed on the
#: facts that can move it from another page (see `state_key`).
NAV_CACHE_SECONDS = readiness.NAV_CACHE_SECONDS

_ERROR_CHARS = 140

_nav_lock = threading.Lock()
_nav_cache: dict = {}


def _step(step_id, title, status, state, short=None, link=None, body=None, more=(),
          defer=False, keep_examples=False):
    """`defer`: a TODO the banner and the accent take only once no other core step is left
    to do (see `_lead`). `keep_examples`: the step carries Keep the examples."""
    return {'id': step_id, 'title': title, 'status': status, 'state': state,
            'short': short or state, 'link': link, 'body': body, 'more': list(more),
            'optional': False, 'defer': defer, 'keep_examples': keep_examples}


def _link(label, endpoint, **values):
    from flask import url_for
    return {'label': label, 'url': url_for(endpoint, **values)}


# ── The four core steps ─────────────────────────────────────────────────────────

def _account_step(ctx):
    """Done once an account of the user's own has synced. The example account opens the later
    steps (they can be tried on it) but never finishes this one: it is a trial until the user
    adds their own account or keeps the examples, which makes them an ordinary account
    (`examples.keep()`, dev/changelog/1288). Until then the step is deferred, so the banner
    leads with the trial's own next step first."""
    title = 'Add your IPTV account(s)'
    accounts = ctx.accounts
    if not accounts:
        return _step('account', title, TODO, 'No account added yet.',
                     "Add your provider's server, username and password. No provider yet? "
                     'Get started has free example channels to try it with.',
                     _link('Accounts', 'accounts.accounts_list'),
                     body="Add your provider's server, username and password, or a playlist "
                          'link. The first sync takes a minute or two.')
    own = [a for a in accounts if not a.is_example]
    if own:
        synced = [a for a in own if a.last_sync_at is not None]
        if not synced:
            return _first_sync_step(title, own)
        channels = sum(a.channel_count or 0 for a in own)
        also = (' The example channels are still loaded beside them.'
                if len(own) < len(accounts) else '')
        return _step('account', title, DONE,
                     f'{len(own)} {plural(len(own), "account")}, '
                     f'{channels:,} channels between them.{also}',
                     link=_link('Accounts', 'accounts.accounts_list'))
    if not any(a.last_sync_at is not None for a in accounts):
        return _first_sync_step(title, accounts)
    return _step('account', title, TODO, 'Only the example channels so far.',
                 'Only the example channels so far. Add your own account, or keep the examples '
                 'if they are all you want.',
                 _link('Accounts', 'accounts.accounts_list'),
                 body='Add your own account, or keep the examples if they are all you want.',
                 defer=True, keep_examples=True)


def _first_sync_step(title, accounts):
    """The account step while none of `accounts` has synced yet: failed, running, or waiting
    for its first sync."""
    from .accounts import next_sync_map
    from .database import (ACCOUNT_STATUS_ERROR, ACCOUNT_STATUS_OK, ACCOUNT_STATUS_SYNCING,
                           ACCOUNT_STATUS_UNSYNCED)
    from .routes.recordings import time_until_filter
    failed = [a for a in accounts if a.status == ACCOUNT_STATUS_ERROR]
    if failed:
        a = failed[0]
        return _step('account', title, PROBLEM,
                     f"{a.name}'s first sync failed: {first_line(a.last_error, _ERROR_CHARS)}",
                     link=_link(a.name, 'accounts.account_detail', account_id=a.id),
                     body='Check the server, username and password on the account page, then '
                          'Sync now.')
    running = [a for a in accounts if a.status == ACCOUNT_STATUS_SYNCING]
    if running:
        a = running[0]
        return _step('account', title, WAITING, f'{a.name} is syncing for the first time.',
                     link=_link(a.name, 'accounts.account_detail', account_id=a.id),
                     body='Nothing to do. This page moves on by itself.')
    # Never synced and neither failing nor running: added and waiting for its first sync.
    # OK is listed because a status with no sync time is still not a sync that happened.
    pending = [a for a in accounts if a.status in (ACCOUNT_STATUS_UNSYNCED, ACCOUNT_STATUS_OK)]
    if not pending:
        raise ValueError(f'account step: unhandled statuses {sorted({a.status for a in accounts})}')
    a = pending[0]
    when = next_sync_map([a]).get(a.id)
    if when is None:
        state = (f"{a.name} has not synced yet, and its scheduled sync is off. Use Sync now on "
                 'the account page.')
        short = state
        body = ('The sync fetches the channel list and the program listings. This page moves on '
                'by itself when it finishes.')
    elif when <= datetime.utcnow():
        # A past time reads "overdue by 3m", which neither "syncs for the first time" nor
        # "starts" can take.
        state = f"{a.name}'s first sync is {time_until_filter(when)}."
        short = state + ' Use Sync now on the account page to start it straight away.'
        body = 'Use Sync now on the account page to start it straight away.'
    else:
        state = f'{a.name} syncs for the first time {time_until_filter(when)}.'
        short = (f"{a.name}'s first sync starts {time_until_filter(when)}. Nothing to do "
                 'until then, or use Sync now on the account page to start it straight away.')
        body = 'Or use Sync now on the account page to start it straight away.'
    return _step('account', title, WAITING, state, short,
                 _link(a.name, 'accounts.account_detail', account_id=a.id), body=body)


def _machine_step(ctx, rows):
    title = 'Set up this machine to record'
    counted = [rows[cid] for cid in MACHINE_CHECKS if not rows[cid]['ignored']]
    bad = [r for r in counted if r['status'] in (readiness.PROBLEM, readiness.UNKNOWN)]
    if bad:
        first = bad[0]
        verb = 'Could not check' if first['status'] == readiness.UNKNOWN else 'Problem with'
        more = f' {len(bad) - 1} more on the Readiness check.' if len(bad) > 1 else ''
        link = first['link'] or _link('Readiness check', 'system.readiness_page')
        if first['status'] == readiness.UNKNOWN:
            # Nothing was shown to be wrong, so nothing is claimed about recording.
            body = 'Reload this page to check again.'
        elif first['id'] == 'storage_dvr':
            body = 'Every recording would fail right away. Fix the folder, then reload this page.'
        else:
            body = f"{first['without']} Fix it, then reload this page."
        return _step('machine', title, PROBLEM,
                     f"{verb} {first['short']}: {first['found']}.{more}", link=link, body=body)
    # None of these three checks can be silenced, so a done step has passed all of them.
    return _step('machine', title, DONE,
                 f"ffmpeg {ctx.tools['ffmpeg'].get('version') or 'installed'} · "
                 f"{ctx.dvr_dir} is writable · times in {rows['timezone']['found']}",
                 link=_link('Settings', 'settings.settings'))


def _guide_step(ctx, rows, account_done):
    title = 'Add a channel to the TV Guide'
    guide = rows['guide_content']
    if guide['status'] == readiness.READY:
        return _step('guide', title, DONE, f"{guide['found']} in the guide.",
                     link=_link('Search', 'channels.channel_browser'))
    if not account_done:
        return _step('guide', title, BLOCKED,
                     'Needs an account first.')
    channels = sum(a.channel_count or 0 for a in ctx.accounts)
    state = f'{channels:,} channels came in, none in the guide yet.'
    return _step('guide', title, TODO, state, f'{state} Find one in Search and add it.',
                 _link('Search', 'channels.channel_browser'),
                 body='Find a channel you watch in Search and press Add to Guide. Channels in the '
                      'guide are also health-checked on a schedule.')


def _record_step(recordings, guide_done):
    title = 'Record something'
    if recordings:
        return _step('record', title, DONE,
                     f'{recordings} {plural(recordings, "recording")} so far, scheduled or '
                     'finished.',
                     link=_link('Recordings', 'recordings.index'))
    if not guide_done:
        return _step('record', title, BLOCKED, 'Needs a channel in the guide first.')
    return _step('record', title, TODO, 'Nothing recorded or scheduled yet.',
                 'Open the TV Guide and click a program to record it.',
                 _link('TV Guide', 'guide.guide'),
                 body='Click a program in the TV Guide, or find it in Search. If the stream '
                      'drops, ChannelBin reconnects and tells you what was lost.')


# ── The optional steps, on the Get started page only ─────────────────────────────

def _test_step(latest, latest_example, account_done, now):
    """Done by a health check on a channel of the user's own. One on an example channel is
    named but does not finish the step: the examples run one themselves, and nothing records
    who started a check."""
    title = 'Check that a channel works'
    if latest is not None:
        name, when = latest
        return _step('test', title, DONE,
                     f'The latest health check was on {name}, {ago(when, now)}.',
                     link=_link('Search', 'channels.channel_browser'))
    if not account_done:
        return _step('test', title, BLOCKED, 'Needs an account first.')
    if latest_example is not None:
        name, when = latest_example
        state = (f'Only an example channel has been checked so far: {name}, '
                 f'{ago(when, now)}.')
    else:
        state = 'No channel has been checked yet.'
    return _step('test', title, TODO, state,
                 link=_link('Search', 'channels.channel_browser'),
                 more=[_link('Channel Groups', 'channel_groups.groups_page')],
                 body="A health check plays a channel briefly and measures it. Use Test now on "
                      "any channel's page.")


def _group_step(groups, example_groups, account_done):
    """Done by a group of the user's own: never the automatic TV Guide health check, and
    never an example group, which `example_groups` names instead."""
    title = 'Group channels that show the same thing'
    if groups:
        return _step('group', title, DONE,
                     f'{groups} channel {plural(groups, "group")} of your own.',
                     link=_link('Channel Groups', 'channel_groups.groups_page'))
    if not account_done:
        return _step('group', title, BLOCKED, 'Needs an account first.')
    state = 'No channel group of your own yet.'
    if example_groups:
        names = join_labels(f'"{n}"' for n in example_groups)
        state += (f' The example {plural(len(example_groups), "group")} {names} '
                  f'{plural(len(example_groups), "shows", "show")} what one is.')
    return _step('group', title, TODO, state,
                 link=_link('Channel Groups', 'channel_groups.groups_page'),
                 body='Group copies of one channel. A recording moves to another copy if its '
                      'stream dies.')


def _rule_step(rules, account_done):
    title = 'Record a show every time it is on'
    if rules:
        return _step('rule', title, DONE,
                     f'{rules} auto-record {plural(rules, "rule")}.',
                     link=_link('Auto-record', 'auto_rules.rules_page'))
    if not account_done:
        return _step('rule', title, BLOCKED, 'Needs an account first.')
    return _step('rule', title, TODO, 'No auto-record rule yet.',
                 link=_link('Auto-record', 'auto_rules.rules_page'),
                 body='Save a program search, and every showing it finds is recorded.')


def _notify_step(ctx):
    from .notifications import SERVICE_LABELS
    title = 'Get told when something breaks'
    names = [SERVICE_LABELS.get(s, s) for s in ctx.notify_enabled]
    if names:
        return _step('notify', title, DONE,
                     f'{join_labels(names)} {"is" if len(names) == 1 else "are"} enabled.',
                     link=_link('Notifications', 'settings.notifications_settings'))
    return _step('notify', title, TODO, 'No notification services are on.',
                 link=_link('Notifications', 'settings.notifications_settings'),
                 body='Without one, you only hear about a failed recording by opening '
                      'ChannelBin.')


# ── Putting it together ─────────────────────────────────────────────────────────

def _lead(steps):
    """The step the banner leads with: the first one not done, in step order, so a new
    install starts at the account even while a later step has a problem, which `_also` keeps
    on the banner (dev/changelog/1367). A deferred
    step waits until no other is left to do. Never a BLOCKED step - one of those always has
    an earlier step that is not done."""
    deferred = None
    for step in steps:
        if step['status'] in (PROBLEM, WAITING, TODO):
            if not step['defer']:
                return step
            deferred = deferred or step
        elif step['status'] == BLOCKED:
            raise ValueError(f"step {step['id']} is blocked with nothing before it to do")
    return deferred


def _also(steps, lead):
    """The core steps after the lead that have a problem: in-order leading must never hide
    one, so the banner names them under its lead."""
    if lead is None:
        return []
    return [s for s in steps if s['status'] == PROBLEM and s['n'] > lead['n']]


def _display(core, optional, lead):
    """Each step's look on the page. The banner's lead is the accented step when it is a
    TODO, so the page and the banner give one answer to "what now"; a lead that is a problem
    or under way carries its own color instead. An optional step is never accented."""
    accent = lead if lead is not None and lead['status'] == TODO else None
    for step in core + optional:
        if step['status'] == TODO:
            step['display'] = NOW if step is accent else PLAIN
        elif step['status'] in DISPLAY:
            step['display'] = DISPLAY[step['status']]
        else:
            raise ValueError(f"step {step['id']}: unknown state {step['status']}")


def state_key(sync_sig=None, recordings=None):
    """The facts that move a step from another page or a background job: a sync starting
    or ending, an account added or deleted, a recording scheduled, a guide row added. The
    menu's cached count is thrown away when any of them changes, including the examples
    being kept. The machine step is not
    here - nothing on a page moves it - and is covered by the cache's age instead.

    A caller that already holds the sync signature or the recording count passes it in."""
    from sqlalchemy import func
    from . import db
    from .accounts import sync_signature
    from .database import Account, Channel, ChannelGroup, Recording
    if sync_sig is None:
        sync_sig = sync_signature()
    if recordings is None:
        recordings = db.session.query(func.count(Recording.id)).scalar() or 0
    # Keeping the examples moves the account step without changing how many accounts exist.
    accounts = tuple(db.session.query(func.count(Account.id),
                                      func.coalesce(func.sum(Account.is_example), 0)).one())
    from .channel_groups import own_guide_row_expr
    # The same own-row count Readiness's guide_content reads.
    guide = ((db.session.query(func.count(Channel.id))
              .filter(own_guide_row_expr()).scalar() or 0)
             + (db.session.query(func.count(ChannelGroup.id))
                .filter(ChannelGroup.in_guide.is_(True), ChannelGroup.is_system.is_(False))
                .scalar() or 0))
    return (sync_sig, accounts, recordings, guide)


def _store_nav(result, key):
    with _nav_lock:
        _nav_cache.update({'at': datetime.utcnow(), 'key': key,
                           'value': {'left': result['total'] - result['done'],
                                     'total': result['total']}})


def cached_nav(key):
    """The menu's count if one is cached, fresh and read at `key`; otherwise None. Never
    evaluates - the context processor that renders the menu runs after a page has loaded its
    rows, and an evaluation there would roll every one of them back."""
    with _nav_lock:
        cached = dict(_nav_cache)
    if (cached.get('at') and cached.get('key') == key
            and (datetime.utcnow() - cached['at']).total_seconds() < NAV_CACHE_SECONDS):
        return cached['value']
    return None


def nav_summary(sync_sig=None, recordings=None) -> dict:
    """{'left': n, 'total': 4} for the /api/nav-status poll: from the cache while it is fresh
    and its facts have not moved, otherwise from a new evaluation. Never breaks the poll."""
    key = state_key(sync_sig, recordings)
    value = cached_nav(key)
    if value is not None:
        return value
    try:
        result = evaluate(key=key)
    except Exception as exc:                              # noqa: BLE001 - never break the poll
        log.warning('setup steps: nav summary failed: %s', exc)
        return {'left': 0, 'total': 0}
    return {'left': result['total'] - result['done'], 'total': result['total']}


def reset_for_tests():
    """Drop the cached menu count. Called by tests/support/app.py."""
    with _nav_lock:
        _nav_cache.clear()


def _gather():
    from sqlalchemy import func
    from . import db
    from .database import Recording
    ctx = readiness.Context()
    payload = readiness.evaluate(ctx=ctx)
    rows = {r['id']: r for r in payload['checks']}
    recordings = db.session.query(func.count(Recording.id)).scalar() or 0
    return ctx, payload, rows, recordings


def _summarize(steps):
    for n, step in enumerate(steps, 1):
        if step['status'] not in STEP_STATES:
            raise ValueError(f"step {step['id']}: unknown state {step['status']}")
        step['n'] = n
    done = sum(1 for s in steps if s['status'] == DONE)
    lead = _lead(steps)
    return {
        'steps': steps,
        'done': done,
        'total': len(steps),
        'finished': lead is None,
        'lead': lead,
        'lead_word': LEAD_WORD[lead['status']] if lead else None,
        'also': _also(steps, lead),
    }


def _has_channels(ctx):
    """Whether any account, the examples included, has synced: what opens the later steps."""
    return any(a.last_sync_at is not None for a in ctx.accounts)


def _core(ctx, rows, recordings):
    account = _account_step(ctx)
    guide = _guide_step(ctx, rows, _has_channels(ctx))
    return [account, _machine_step(ctx, rows), guide,
            _record_step(recordings, guide['status'] == DONE)]


def evaluate(key=None) -> dict:
    """Every core step's state, the count done and the step to lead with.

    Builds its own Readiness Context, whose database write probe rolls back the whole
    session transaction - so a route calls this before it loads any ORM row it means to
    render, or every one of them is expired and reloaded lazily.
    """
    if key is None:
        key = state_key()
    ctx, _payload, rows, recordings = _gather()
    result = _summarize(_core(ctx, rows, recordings))
    _store_nav(result, key)
    return result


def page() -> dict:
    """`evaluate()`'s answer plus what only the Get started page shows: the optional steps,
    each step's look, and which capabilities the Readiness numbers are counting right now.
    The same rule about loading rows first applies."""
    from sqlalchemy import func
    from . import db
    from .database import Account, AutoRule, Channel, ChannelGroup, ChannelTest
    key = state_key()
    ctx, payload, rows, recordings = _gather()
    result = _summarize(_core(ctx, rows, recordings))
    _store_nav(result, key)

    account_done = _has_channels(ctx)

    def latest_test(example):
        row = (db.session.query(Channel.name, ChannelTest.test_started_at)
               .join(Channel, Channel.id == ChannelTest.channel_id)
               .join(Account, Account.id == Channel.account_id)
               .filter(Account.is_example.is_(example))
               .order_by(ChannelTest.id.desc()).first())
        return tuple(row) if row else None

    groups = (db.session.query(func.count(ChannelGroup.id))
              .filter(ChannelGroup.is_system.is_(False), ChannelGroup.is_example.is_(False))
              .scalar() or 0)
    example_groups = [n for (n,) in db.session.query(ChannelGroup.name)
                      .filter(ChannelGroup.is_example.is_(True)).order_by(ChannelGroup.id)]
    rules = db.session.query(func.count(AutoRule.id)).scalar() or 0
    optional = [_test_step(latest_test(False), latest_test(True), account_done, ctx.now),
                _group_step(groups, example_groups, account_done),
                _rule_step(rules, account_done),
                _notify_step(ctx)]
    for n, step in enumerate(optional, len(result['steps']) + 1):
        step['optional'] = True
        step['n'] = n
    _display(result['steps'], optional, result['lead'])
    result['optional'] = optional
    result['examples'] = examples.summary()
    # "Try it with example channels" is offered only on an install with no account at all:
    # once there is one, examples would only clutter it.
    result['offer_examples'] = (examples.offer() if not ctx.accounts and result['examples'] is None
                                else None)

    caps = payload['headline_capabilities']
    blocked = [c for c in caps if c['state'] == readiness.CANNOT]
    degraded = [c for c in caps if c['state'] == readiness.DEGRADED]
    result['readiness'] = {
        'blocked': [c['label'] for c in blocked],
        'degraded': [c['label'] for c in degraded],
        # Whether some of the numbers are the guide being empty, which the steps clear.
        'clears_some': any('guide_content' in c['blockers'] + c['degraded']
                           for c in blocked + degraded),
    }
    return result
