"""What the Rules pages show: the list (templates/rules.html) and a rule's own page
(templates/rule_detail.html), built from the rules, their ledger and the recordings it names
(app/auto_rules.py, DESIGN-autoschedule.md §8, mockup 42, dev/changelog/1189).

Three things to keep in mind:

* **A rule has exactly one state, and the order of rule_state()'s checks is the precedence.**
  Paused wins over everything (a paused rule is not checked, whatever else is true); a rule
  that cannot run says so before anything about its cap. `last_error` is "could not run" and
  nothing else - a check that ran but could not place a showing writes `last_problems`, which
  is a notice on a running rule, never "Not running".
* **A pick's badge is its recording's status, in the words the Recordings page uses**
  (fmt_utils.rec_status_display), because that is the question once a pick is made. A skip's
  badge is its verdict. Every action and every removed-recording stamp is named.
* **Everything here is a fixed number of queries per page**, however many rules or ledger
  rows there are - the list is a case in tests/test_scaling_pages.py, and so is a rule's page.
  Formatting reads `tz`/`h24` once and hands them down.
"""
import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import func

from flask import url_for

from . import admission, auto_rules, db, history_filter
from .database import (
    Account, AutoRule, CANCEL_BEFORE_START, CANCEL_DURING_CAPTURE, CANCEL_GROUP_CHANGE,
    Channel, ChannelGroup, EPGEntry, REC_STATUS_ABORTED, REC_STATUS_COMPLETED,
    REC_STATUS_FAILED, REC_STATUS_SCHEDULED, RULE_MATCH_SCHEDULED, RULE_MATCH_SKIPPED_CAP,
    RULE_MATCH_SKIPPED_EXISTING, RULE_MATCH_SKIPPED_LIMIT, RULE_MATCH_SKIPPED_REPEAT,
    RULE_MATCH_SKIPPED_REPLAY, RULE_MATCH_USER_MODIFIED, Recording, RecordingProfile, RuleMatch,
    SPORTS_AIRING_UNKNOWN,
)
from .fmt_utils import counted

log = logging.getLogger(__name__)

STATE_PAUSED = 'paused'
STATE_BROKEN = 'broken'
STATE_NEW = 'new'
STATE_CAP = 'cap'
STATE_ON = 'on'

#: (badge class, badge label, row edge class) for each state. The edge colors the list row's
#: left border the way the recordings list colors a recording's.
STATE_UI = {
    STATE_ON: ('b-done', 'On', 'rs-on'),
    STATE_CAP: ('b-warn', 'At its cap', 'rs-cap'),
    STATE_BROKEN: ('b-fail', 'Not running', 'rs-broken'),
    STATE_PAUSED: ('b-paused', 'Paused', 'rs-paused'),
    STATE_NEW: ('b-sched', 'Not checked', 'rs-new'),
}

#: The cards of a rule's page, in their default order, and what Customize sections calls
#: them. The status bar above them is not one: it is the rule's state and never moves.
SECTIONS = ('games', 'coming', 'search', 'checks', 'settings', 'history')
SECTION_NAMES = {'games': 'Expected games', 'coming': 'Coming up', 'search': 'What it searches for',
                 'checks': 'Checks', 'settings': 'Settings', 'history': 'History'}


def section_names(sports) -> dict:
    """SECTION_NAMES with the Expected card named for the rule's league's own word (`sports` is
    page_context()'s, None for a rule that names nothing)."""
    return {**SECTION_NAMES, 'games': f'Expected {sports["many"]}'} if sports else SECTION_NAMES


def sections_for(rule) -> list:
    """The page's cards: Expected games only on a rule that names a league (dev/changelog/1490),
    first by default, since the games are what such a rule is for."""
    return [s for s in SECTIONS if s != 'games' or rule.sports_league_id]
#: The user-prefs row holding that order - one layout for every rule.
SECTIONS_PREF_KEY = 'rule_detail_sections'

#: History's filter chips: (key, label). The bucket each row falls in is ledger_entry()'s.
HISTORY_FILTERS = (
    ('all', 'All'),
    ('rec', 'Recorded'),
    ('bad', 'Failed or stopped'),
    ('gone', 'Cancelled or deleted'),
    ('skip', 'Skipped'),
)
#: How many History rows a page shows at first, and how many more each "Show more" adds.
HISTORY_PAGE = 12

_WARNED = 'Scheduled with a warning:'
#: The engine's retrack sentences (auto_rules._move_recording and its two siblings), picked
#: out of a row's detail so the page can set them apart.
_MOVED = re.compile(r'(Moved with the program[^.]*\.|The guide moved the program to [^.]*\.)')


def rule_state(rule, cap_waiting: int) -> str:
    """The rule's one state. Each check names a state, in precedence order."""
    if not rule.enabled:
        return STATE_PAUSED
    if rule.last_error:
        return STATE_BROKEN
    if rule.last_evaluated_at is None:
        return STATE_NEW
    if cap_waiting:
        return STATE_CAP
    return STATE_ON


def first_check_wait():
    """What a rule's first check is waiting behind right now, as "an account sync is
    running (Account 3)", or None when nothing holds it back. Read from admission's registry
    for display only - the check itself asks admission when it runs."""
    blockers = admission.BLOCKED_BY[admission.KIND_RULES]
    for kind, label, _age in admission.describe_active():
        if kind in blockers:
            return f'{admission.KIND_LABELS[kind]} is running' + (f' ({label})' if label else '')
    return None


def _cap_of(rule, default_cap):
    return default_cap if rule.max_upcoming is None else rule.max_upcoming


# ---------------------------------------------------------------------------
# The ledger, row by row
# ---------------------------------------------------------------------------

def _never_started(cancel_reason) -> bool:
    return cancel_reason in (CANCEL_BEFORE_START, CANCEL_GROUP_CHANGE)


def ledger_entry(m, rec, names, *, now, tz, h24) -> dict:
    """One ledger row as the page shows it. `m` is a RuleMatch row (columns only), `rec` the
    recording it names - (id, name, status, cancel_reason, gave_up_reason) - or None, `names` is
    {'channels': {id: name}, 'groups': {id: name}}.

    `bucket` is which History filter the row falls in, or None for a row only All shows (a
    pick still being recorded, one you edited)."""
    from .fmt_utils import rec_status_display
    from .tz_utils import day_label, format_local
    past = m.program_start_time <= now
    action = m.action_taken
    badge, pulse, bucket, fate = None, False, None, ''
    if action == RULE_MATCH_SCHEDULED:
        if rec is not None:
            _section, _edge, cls, label, pulse = rec_status_display(rec.status)
            badge = (cls, label)
            if rec.status == REC_STATUS_COMPLETED and rec.gave_up_reason:
                bucket = 'bad'
                fate = 'The capture ended early, so a later airing of it is not a repeat.'
            elif rec.status == REC_STATUS_COMPLETED:
                bucket = 'rec'
            elif rec.status == REC_STATUS_FAILED:
                bucket = 'bad'
                fate = 'The recording failed, so a later airing of it is not a repeat.'
            elif rec.status == REC_STATUS_ABORTED:
                if rec.cancel_reason == CANCEL_GROUP_CHANGE:
                    bucket, fate = 'gone', 'A change to its channel group called it off.'
                elif _never_started(rec.cancel_reason):
                    bucket, fate = 'gone', 'It was cancelled before it started.'
                elif rec.cancel_reason == CANCEL_DURING_CAPTURE:
                    bucket, fate = 'bad', 'You aborted it while it was recording.'
                else:
                    bucket, fate = 'bad', 'It was cancelled after it started.'
        elif m.removed_status == REC_STATUS_SCHEDULED:
            badge, bucket = ('b-abort', 'Cancelled'), 'gone'
            fate = 'You cancelled it before it started, so this rule will not schedule it again.'
        elif m.removed_status == REC_STATUS_COMPLETED:
            badge, bucket = ('b-abort', 'Deleted'), 'gone'
            fate = 'It was recorded, and later deleted.'
        elif m.removed_status == REC_STATUS_FAILED:
            badge, bucket = ('b-fail', 'Failed'), 'bad'
            fate = 'The recording failed, and was later deleted.'
        elif m.removed_status == REC_STATUS_ABORTED:
            badge = ('b-abort', rec_status_display(REC_STATUS_ABORTED)[3])
            bucket = 'gone' if _never_started(m.removed_cancel_reason) else 'bad'
            fate = 'It was cancelled, and its recording was later deleted.'
        elif m.removed_status is not None:
            badge, bucket = ('b-abort', rec_status_display(m.removed_status)[3]), 'gone'
            fate = 'Its recording was deleted.'
        else:
            # A pick with no recording and no stamp of what happened to it - not something the
            # engine writes. Shown as what is known rather than guessed at.
            log.warning('Auto-record rule #%s: ledger row %s is a pick with no recording and '
                        'no removal stamp', m.rule_id, m.id)
            badge, bucket = ('b-abort', 'Removed'), 'gone'
            fate = 'Its recording is gone, and nothing recorded why.'
    elif action == RULE_MATCH_SKIPPED_EXISTING:
        badge, bucket = ('b-abort', 'Has a recording'), 'skip'
    elif action == RULE_MATCH_SKIPPED_REPEAT:
        badge, bucket = ('b-abort', 'Repeat'), 'skip'
    elif action == RULE_MATCH_SKIPPED_CAP:
        # Upcoming, it is still waiting for room; once aired, it never got any.
        badge, bucket = ('b-warn', 'Cap reached' if past else 'Waiting: cap'), 'skip'
    elif action == RULE_MATCH_SKIPPED_LIMIT:
        badge, bucket = ('b-abort', 'Over the limit'), 'skip'
    elif action == RULE_MATCH_SKIPPED_REPLAY:
        badge, bucket = ('b-abort', 'Replay'), 'skip'
    elif action == RULE_MATCH_USER_MODIFIED:
        badge = ('b-warn', 'You edited it')
        fate = 'Your edited recording:' if rec is not None else 'Its recording was deleted.'
    else:
        log.error('Auto-record rule #%s: ledger row %s has unknown action %r',
                  m.rule_id, m.id, action)
        badge = ('b-abort', action)

    detail = m.detail or ''
    parts = []
    for i, chunk in enumerate(_MOVED.split(detail)):
        if not chunk:
            continue
        if i % 2:
            parts.append((chunk, 'moved'))
        elif _WARNED in chunk:
            before, _sep, after = chunk.partition(_WARNED)
            if before:
                parts.append((before, ''))
            parts.append((_WARNED + after, 'warned'))
        else:
            parts.append((chunk, ''))

    group = names['groups'].get(m.group_id) if m.group_id is not None else None
    channel = names['channels'].get(m.channel_id) if m.channel_id is not None else None
    if channel is None and m.group_id is None:
        # A pick on a channel no account has a row for is named as its lineup names it.
        channel = names.get('without_row', {}).get(m.provider_channel_id)
    return {
        'id': m.id,
        'action': action,
        'start': m.program_start_time,
        'day': day_label(m.program_start_time, now, tz),
        'time': format_local(m.program_start_time, 'clock', tz=tz, h24=h24),
        'title': m.program_title or '',
        'sub': m.program_sub_title or '',
        'where': group or channel or '-',
        'via': channel if group else '',
        'badge': badge,
        'pulse': pulse,
        'detail': parts,
        'warned': _WARNED in detail,
        'moved': bool(_MOVED.search(detail)),
        'fate': fate,
        'rec': {'id': rec.id, 'name': rec.name} if rec is not None else None,
        'bucket': bucket,
        'scheduled': (action == RULE_MATCH_SCHEDULED and rec is not None
                      and rec.status == REC_STATUS_SCHEDULED),
    }


def _names_without_row(picks, channel_names: dict) -> dict:
    """{provider channel id: name} for the picks whose channel row is gone and whose
    channel no account has a row for: the name its lineup gives it
    (provider_lineups.without_row()). One query, none when every pick has its row."""
    from . import provider_lineups
    found = provider_lineups.without_row(
        p.provider_channel_id for p in picks
        if p.group_id is None and p.channel_id not in channel_names)
    return {pc_id: name or provider_lineups.UNNAMED_CHANNEL
            for pc_id, (name, _logo) in found.items()}


def _ledger_rows(rule_ids):
    """Every ledger row of these rules (columns only), with the recordings and names they
    point at, in four queries however many rows there are."""
    if not rule_ids:
        return [], {}, {'channels': {}, 'groups': {}}
    rows = db.session.query(
        RuleMatch.id, RuleMatch.rule_id, RuleMatch.channel_id, RuleMatch.group_id,
        RuleMatch.provider_channel_id,
        RuleMatch.program_title, RuleMatch.program_sub_title, RuleMatch.program_start_time,
        RuleMatch.action_taken, RuleMatch.recording_id, RuleMatch.removed_status,
        RuleMatch.removed_cancel_reason, RuleMatch.detail, RuleMatch.title_key,
        RuleMatch.episode_key, RuleMatch.sports_event_tsdb_id, RuleMatch.sports_start_from,
    ).filter(RuleMatch.rule_id.in_(sorted(rule_ids))).all()
    rec_ids = sorted({r.recording_id for r in rows if r.recording_id is not None})
    recs = {r.id: r for r in db.session.query(
        Recording.id, Recording.name, Recording.status, Recording.cancel_reason,
        Recording.gave_up_reason
    ).filter(Recording.id.in_(rec_ids))} if rec_ids else {}
    channel_ids = sorted({r.channel_id for r in rows if r.channel_id is not None})
    group_ids = sorted({r.group_id for r in rows if r.group_id is not None})
    names = {
        'channels': dict(db.session.query(Channel.id, Channel.name).filter(
            Channel.id.in_(channel_ids))) if channel_ids else {},
        'groups': dict(db.session.query(ChannelGroup.id, ChannelGroup.name).filter(
            ChannelGroup.id.in_(group_ids))) if group_ids else {},
    }
    names['without_row'] = _names_without_row(rows, names['channels'])
    return rows, recs, names


def _cap_waiting(rule_ids, now) -> dict:
    if not rule_ids:
        return {}
    return dict(db.session.query(RuleMatch.rule_id, func.count(RuleMatch.id)).filter(
        RuleMatch.rule_id.in_(sorted(rule_ids)),
        RuleMatch.action_taken == RULE_MATCH_SKIPPED_CAP,
        RuleMatch.program_start_time > now,
    ).group_by(RuleMatch.rule_id))


# ---------------------------------------------------------------------------
# A search in words, for every rule at once
# ---------------------------------------------------------------------------

def _searches(rules, tz, h24, *, with_gone=False) -> dict:
    """{rule id: describe_state() answer, or None for a spelling that no longer parses}.
    The account and channel names every search names are read once."""
    from .channel_search import SearchStateError, describe_state
    states = {}
    for r in rules:
        try:
            states[r.id] = auto_rules.parse_search(r.search_params)
        except SearchStateError:
            states[r.id] = None
    acct_ids, chan_ids = set(), set()
    for st in states.values():
        if st is None:
            continue
        for f in st.filters:
            if f.key == 'acct':
                acct_ids |= {int(v) for v in f.values + f.ex if str(v).isdecimal()}
            elif f.key == 'chan':
                chan_ids |= {int(v) for v in f.values + f.ex if str(v).isdecimal()}
    accounts = dict(db.session.query(Account.id, Account.name).filter(
        Account.id.in_(sorted(acct_ids)))) if acct_ids else {}
    channels = dict(db.session.query(Channel.id, Channel.name).filter(
        Channel.id.in_(sorted(chan_ids)))) if chan_ids else {}
    known = auto_rules.known_names([s for s in states.values() if s is not None]) \
        if with_gone else None
    out = {}
    for rid, st in states.items():
        if st is None:
            out[rid] = None
            continue
        out[rid] = describe_state(
            st, account_names=accounts, channel_names=channels,
            gone=auto_rules.gone_values(st, known) if known else None, tz=tz, h24=h24)
    return out


def search_urls(rule_id, search_params):
    """(Open search, Edit search) links for a rule. Open search is the stored spelling as
    written - the rule's exact preview; Edit search adds the `rule=<id>` action context
    through to_params(), never by editing the string. A spelling that no longer parses opens
    a blank Programs search in that context, which is how it gets fixed."""
    from dataclasses import replace
    from urllib.parse import urlencode

    from flask import url_for

    from .channel_search import GRAIN_AIRINGS, SearchState, SearchStateError
    base = url_for('channels.channel_browser')
    try:
        state = auto_rules.parse_search(search_params)
    except SearchStateError:
        state = SearchState(grain=GRAIN_AIRINGS)
    return (f'{base}?{search_params}',
            f'{base}?{urlencode(replace(state, rule=str(rule_id)).to_params(explicit=True))}')


def dialog_data(rule, described, edit_search_url, team_names=None) -> dict:
    """What the edit dialog (auto-rule-modal.js openAutoRuleModal, edit mode) starts from:
    the rule's settings, its search as lines of text, and where Edit search goes. `team_names`
    is auto_rules_sports.team_names() over every rule a page lists, read once; the rule's team is
    named so the dialog keeps offering it after its stored games are gone."""
    if team_names is None:
        from .auto_rules_sports import team_names as read_names
        team_names = read_names([rule.sports_team_tsdb_id])
    if described is None:
        lines = [['Search', 'Its search can no longer be read.']]
    else:
        lines = [[ln['label'], ('not ' if ln['neg'] else '') + ' or '.join(
            v['text'] + (' (no longer exists)' if v['gone'] else '') for v in ln['values'])]
            for ln in described['lines']]
    return {'id': rule.id, 'name': rule.name, 'profile_id': rule.profile_id,
            'skip_repeats': bool(rule.skip_repeats), 'limit_count': rule.limit_count,
            'limit_window_hours': rule.limit_window_hours, 'max_upcoming': rule.max_upcoming,
            'sports_league_id': rule.sports_league_id,
            'sports_team_tsdb_id': rule.sports_team_tsdb_id,
            'sports_team_name': team_names.get(rule.sports_team_tsdb_id),
            'sports_skip_replays': bool(rule.sports_skip_replays),
            'sports_event_channels': bool(rule.sports_event_channels),
            'sports_sessions': bool(rule.sports_sessions),
            'search_lines': lines, 'edit_search_url': edit_search_url}


def _search_tip(described) -> str:
    if described is None:
        return 'What it searches for:\nIts search can no longer be read.'
    lines = [f'{ln["label"]}: {"not " if ln["neg"] else ""}'
             f'{" or ".join(v["text"] for v in ln["values"])}' for ln in described['lines']]
    return 'What it searches for:\n' + '\n'.join(lines)


# ---------------------------------------------------------------------------
# The guide strip on the list
# ---------------------------------------------------------------------------

def guide_strip(now, tz, h24) -> dict:
    """{tone, title, sub} for the line above the list: how far the guide reaches and what
    will refresh it. 'warn' when a rule cannot see a day ahead, or nothing will refresh it."""
    from .tz_utils import ago, format_local
    reach = db.session.query(func.max(EPGEntry.start_time)).scalar()
    total, sync_on, next_sync, last_sync = db.session.query(
        func.count(Account.id),
        func.sum(db.case((Account.sync_enabled.is_(True), 1), else_=0)),
        func.min(db.case((Account.sync_enabled.is_(True), Account.next_sync_at))),
        func.max(Account.last_sync_at),
    ).one()
    sync_on = int(sync_on or 0)
    at = (lambda dt: format_local(dt, 'day_datetime', tz=tz, h24=h24))
    if not total:
        return {'tone': 'warn', 'title': 'There are no accounts yet, so the guide is empty and '
                                         'no rule can schedule anything.',
                'sub': 'Rules can only record what the guide lists. Add an account, and the '
                       'guide fills on its first sync.'}
    if sync_on == 0:
        sync = (f'automatic sync is off on {"the only account" if total == 1 else f"all {total:,} accounts"}')
    else:
        sync = f'{sync_on:,} of {counted(total, "account")} sync automatically'
    last = f' The last refresh was {ago(last_sync, now)}.' if last_sync else ''
    if reach is None:
        return {'tone': 'warn', 'title': 'The guide is empty, so no rule can schedule anything.',
                'sub': f'Rules can only record what the guide lists, and {sync}.{last}'}
    when = at(reach) if reach > now else f'{at(reach)}, which has passed'
    if reach - now < auto_rules.GUIDE_REACH_MIN:
        nothing = ', and nothing will refresh it' if sync_on == 0 else ''
        nxt = (f' The next refresh is {at(next_sync)}.' if sync_on and next_sync else '')
        return {'tone': 'warn', 'title': f'The guide ends {when}{nothing}.',
                'sub': f'Rules can only schedule what the guide lists, and {sync}. Nothing '
                       f'after that time is scheduled until an account syncs.{nxt}{last}'}
    if sync_on and next_sync:
        tail = f'; the next refresh is {at(next_sync)}.'
    elif sync_on:
        tail = '.'
    else:
        tail = f', but {sync}, so nothing will refresh it.'
    return {'tone': 'muted',
            'title': f'The guide reaches {when}. Rules check it every hour and after every '
                     f'guide refresh{tail}',
            'sub': ''}


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------

def _state_tip(state, rule, scheduled, cap, waiting, wait, now):
    from .tz_utils import ago
    if state == STATE_ON:
        return ('On.\nChecks the guide every hour and after every guide refresh. Last checked '
                f'{ago(rule.last_evaluated_at, now)}.')
    if state == STATE_CAP:
        return (f'At its cap.\n{counted(scheduled, "recording")} scheduled, the most this rule '
                f'may have at once ({cap:,}). {counted(waiting, "showing waits", "showings wait")} '
                'until one of them is over.')
    if state == STATE_BROKEN:
        return (f'Not running.\n{rule.last_error}\nIt schedules nothing new until this is fixed. '
                'What it already scheduled still records.')
    if state == STATE_PAUSED:
        return 'Paused.\nIt schedules nothing new. What it already scheduled still records.'
    if state == STATE_NEW:
        return ('Not checked yet.\nIts first check is waiting'
                + (f': {wait}. It runs as soon as that finishes.' if wait
                   else ' to run, at the latest within the hour.'))
    raise ValueError(f'unknown rule state {state!r}')


def list_context(now=None) -> dict:
    """Everything templates/rules.html renders. A fixed number of queries however many
    rules and ledger rows there are."""
    from .config import load_config
    from .tz_utils import ago, day_label, format_local, get_display_tz, is_24h
    now = now or datetime.utcnow()
    tz, h24 = get_display_tz(), is_24h()
    default_cap = auto_rules.default_cap(load_config())
    rules = AutoRule.query.order_by(func.lower(AutoRule.name), AutoRule.id).all()
    ids = [r.id for r in rules]
    scheduled = auto_rules.scheduled_counts(ids)
    waiting = _cap_waiting(ids, now)
    searches = _searches(rules, tz, h24)
    from .auto_rules_sports import team_names
    teams = team_names([r.sports_team_tsdb_id for r in rules])
    wait = first_check_wait() if any(r.enabled and r.last_evaluated_at is None for r in rules) \
        else None

    # The next recording of each rule: its earliest upcoming pick whose recording is still
    # SCHEDULED. Only the picks are read - a rule holds at most its cap of them.
    picks = db.session.query(
        RuleMatch.id, RuleMatch.rule_id, RuleMatch.channel_id, RuleMatch.group_id,
        RuleMatch.provider_channel_id,
        RuleMatch.program_title, RuleMatch.program_sub_title, RuleMatch.program_start_time,
        RuleMatch.detail,
    ).join(Recording, Recording.id == RuleMatch.recording_id).filter(
        RuleMatch.rule_id.in_(ids), RuleMatch.action_taken == RULE_MATCH_SCHEDULED,
        RuleMatch.program_start_time > now, Recording.status == REC_STATUS_SCHEDULED,
    ).order_by(RuleMatch.program_start_time, RuleMatch.id).all() if ids else []
    nxt = {}
    for p in picks:
        nxt.setdefault(p.rule_id, p)
    channel_ids = sorted({p.channel_id for p in nxt.values() if p.channel_id is not None})
    group_ids = sorted({p.group_id for p in nxt.values() if p.group_id is not None})
    chan_names = dict(db.session.query(Channel.id, Channel.name).filter(
        Channel.id.in_(channel_ids))) if channel_ids else {}
    group_names = dict(db.session.query(ChannelGroup.id, ChannelGroup.name).filter(
        ChannelGroup.id.in_(group_ids))) if group_ids else {}

    bare_names = _names_without_row(list(nxt.values()), chan_names)

    out = []
    for r in rules:
        n = scheduled.get(r.id, 0)
        state = rule_state(r, waiting.get(r.id, 0))
        cls, label, edge = STATE_UI[state]
        described = searches.get(r.id)
        urls = search_urls(r.id, r.search_params)
        p = nxt.get(r.id)
        if state == STATE_NEW:
            next_cell = {'head': 'Waiting for its first check',
                         'sub': wait or 'It runs within the hour'}
        elif p is not None:
            where = (group_names.get(p.group_id) or chan_names.get(p.channel_id)
                     or bare_names.get(p.provider_channel_id) or '')
            what = p.program_sub_title or p.program_title or ''
            next_cell = {'day': day_label(p.program_start_time, now, tz),
                         'time': format_local(p.program_start_time, 'clock', tz=tz, h24=h24),
                         'sub': ' · '.join(x for x in (what, where) if x),
                         'warned': _WARNED in (p.detail or '')}
        elif state == STATE_PAUSED:
            next_cell = {'head': 'Nothing scheduled', 'sub': 'Paused, so nothing new is added'}
        elif state == STATE_BROKEN:
            next_cell = {'head': 'Nothing scheduled', 'sub': 'Not running until it is fixed'}
        else:
            next_cell = {'head': 'Nothing in the guide yet',
                         'sub': (f'The guide reaches {day_label(r.last_guide_reach, now, tz)}'
                                 if r.last_guide_reach else 'The guide holds nothing for it')}
        out.append({
            'id': r.id, 'name': r.name, 'enabled': bool(r.enabled), 'state': state,
            'badge': (cls, label), 'edge': edge,
            'badge_tip': _state_tip(state, r, n, _cap_of(r, default_cap), waiting.get(r.id, 0),
                                    wait, now),
            'summary': described['summary'] if described else 'Its search can no longer be read',
            'search_tip': _search_tip(described),
            'search_url': urls[0],
            'edit_search_url': urls[1],
            'dialog': dialog_data(r, described, urls[1], teams),
            'next': next_cell,
            'problems': bool(r.last_problems) and state != STATE_BROKEN,
            'scheduled': n,
            'checked': ago(r.last_evaluated_at, now, none_value='Never'),
            'checked_at': format_local(r.last_evaluated_at, 'day_datetime', none_value='',
                                       tz=tz, h24=h24),
        })
    return {'rules': out, 'scheduled_total': sum(scheduled.values()),
            'guide': guide_strip(now, tz, h24)}


# ---------------------------------------------------------------------------
# A rule's page
# ---------------------------------------------------------------------------

def _profile_name(rule):
    if rule.profile_id is None:
        return None
    return db.session.query(RecordingProfile.name).filter(
        RecordingProfile.id == rule.profile_id).scalar()


def _lead(rule, profile, about=None):
    prof = f'the {profile} profile' if profile else "each showing's own default profile"
    out = f'Records each upcoming showing its search finds, once, with {prof}. '
    out += ('A showing that repeats something already recorded is skipped. ' if rule.skip_repeats
            else 'Repeats are recorded too. ')
    if rule.limit_count and rule.limit_window_hours:
        out += (f'It takes at most {rule.limit_count:,} within any '
                f'{counted(rule.limit_window_hours, "hour")}. ')
    if about:
        from . import sports_words
        from .auto_rules_sports import rule_words
        one, many = rule_words(rule)
        clauses = [f'records each {one} once']
        if rule.sports_skip_replays:
            clauses.append(f'skips a replay while the {one}\'s first airing is scheduled or recorded')
        if rule.sports_event_channels:
            clauses.append(f'records {sports_words.a(one)} from an event channel when the guide has no listing of it')
        if rule.sports_sessions:
            clauses.append(f'counts practice, qualifying and shootouts among its {many}')
        joined = clauses[0] if len(clauses) == 1 else ', '.join(clauses[:-1]) + ' and ' + clauses[-1]
        out += f'It is about {about}, from the Sports page, and {joined}. '
    return out + ('Recordings it makes are ordinary recordings: they fail over, wait for a '
                  'connection and show up in Recordings like any other.')


def settings_items(rule, profile, default_cap, about=None, sessions=False) -> list:
    """The Settings card's chips (util.js settingChipsHtml), each opening the edit dialog on
    its own field. `sessions`: the league has practice or qualifying to offer
    (auto_rules_sports.league_has_sessions), when its chip is shown."""
    cap = _cap_of(rule, default_cap)
    cap_text = (f'{cap:,} scheduled at once' if cap else 'No cap') \
        + (' (the default)' if rule.max_upcoming is None else '')
    limit = (f'At most {rule.limit_count:,} within {counted(rule.limit_window_hours, "hour")}'
             if rule.limit_count and rule.limit_window_hours else 'None')
    profile_chip = {'focus': 'profile', 'label': 'Recording profile',
                    'value': profile or "Each showing's default profile",
                    'tip': "Its padding is what keeps a program that runs long. Each showing's default is "
                           'the profile its own Record button would pick.'}
    from . import sports_words
    from .auto_rules_sports import rule_words
    one, many = rule_words(rule)
    about_chip = {'focus': 'sports', 'label': 'About', 'value': about or 'Nothing',
                  'tip': f'A league or team from Sports. Lets this rule show the {many} it '
                         f'expects, record each {one} once, and skip replays.'}
    repeats_chip = {'focus': 'repeats', 'label': 'Skip repeats', 'value': 'On' if rule.skip_repeats else 'Off',
                    'tip': 'A showing whose title AND episode title both match an earlier airing that was '
                           'already recorded is skipped. Showings without an episode title are never '
                           'skipped as repeats.'}
    replays_chip = {'focus': 'sports-replays', 'label': 'Skip game replays',
                    'value': 'On' if about and rule.sports_skip_replays else 'Off',
                    'tip': f'Leaves out a listing TheSportsDB matched as a replay while the {one}\'s first '
                           'airing is scheduled or recorded, by this rule or any other way.'}
    channels_chip = {'focus': 'sports-channels', 'label': 'Event channels',
                     'value': 'When the guide has no listing' if about and rule.sports_event_channels else 'Off',
                     'tip': f'Records {sports_words.a(one)} from a channel whose name names it, when the guide has no '
                            f'listing of the {one} at all.'}
    sessions_chip = {'focus': 'sports-sessions', 'label': 'Practice and qualifying',
                     'value': 'Recorded' if about and rule.sports_sessions else 'Off',
                     'tip': 'Counts practice, qualifying and shootouts among the league\'s events this rule '
                            'records. A sprint is a race and is always counted.'}
    # The order mockup 52 drew: what the rule is about beside its profile, and the two game options
    # beside repeats (dev/changelog/1490, 1491); sessions after them (dev/changelog/1633).
    return [
        profile_chip, about_chip, repeats_chip, replays_chip, channels_chip,
        *([sessions_chip] if about and (sessions or rule.sports_sessions) else []),
        {'focus': 'limit', 'label': 'Limit', 'value': limit,
         'tip': 'At most X within Y hours, measured on start times. Optional; most series '
                'need none.'},
        {'focus': 'cap', 'label': 'Cap', 'value': cap_text,
         'tip': 'The most recordings this rule may have scheduled at once, a guard against a '
                'rule broader than meant.'},
    ]


def _action_message(state, scheduled, cap, cap_waiting, nxt):
    if state == STATE_ON:
        if nxt is not None:
            return f'{counted(scheduled, "recording")} scheduled. The next is {nxt}.'
        return 'Nothing scheduled: nothing it matches is in the guide yet.'
    if state == STATE_CAP:
        return (f'{counted(scheduled, "recording")} scheduled; its cap is {cap:,}. '
                f'{counted(cap_waiting, "showing is", "showings are")} waiting for room.')
    if state == STATE_BROKEN:
        return 'Not running. It schedules nothing new until this is fixed.'
    if state == STATE_PAUSED:
        return 'Paused. It schedules nothing new.'
    if state == STATE_NEW:
        return 'Waiting for its first check.'
    raise ValueError(f'unknown rule state {state!r}')


def _game_notices(sports) -> list:
    """The page's half of the AUTO_RULE_GAME_UNLISTED alert, from the same reader."""
    if not sports or not sports['unrecordable']:
        return []
    games = '; '.join(f'{title}, {w["day"]} {w["time"]}' for title, w in sports['unrecordable'])
    n = len(sports['unrecordable'])
    from . import sports_words
    return [('warn', f'{sports_words.a(sports["one"]).capitalize()} this rule is about has nothing to record it from.'
             if n == 1 else f'{n} {sports["many"]} this rule is about have nothing to record them from.',
             f'{games}. {sports["unrecordable_reason"]} so '
             f'this rule cannot record {"it" if n == 1 else "them"}. If a channel you know of carries '
             f'{"it" if n == 1 else "one"}, record that channel by hand. This clears itself when a '
             'listing or an event channel appears, and the same warning is on the Alerts page.', '')]


def _notices(state, rule, scheduled, cap, cap_waiting, wait, now, tz, h24, sync_on):
    """[(tone, strong, text, action)] above the status bar - the rule's problems in words.
    `action` is the data-act of the one button a notice carries, or ''."""
    from .tz_utils import format_local
    out = []
    if state == STATE_BROKEN:
        out.append(('warn', 'This rule is not running.',
                    f'{rule.last_error} It schedules nothing new until this is fixed. The '
                    'recordings it already scheduled still record.', 'edit-search'))
    if rule.last_problems and state != STATE_BROKEN:
        out.append(('warn', 'Its last check could not schedule everything it found.',
                    f'{rule.last_problems} The next check tries again.', ''))
    if state == STATE_CAP:
        out.append(('warn', f'{counted(cap_waiting, "showing is", "showings are")} waiting for '
                            'room under the cap.',
                    f'This rule may have {cap:,} recordings scheduled at once and has '
                    f'{scheduled:,}. The rest are scheduled as earlier ones finish, if they have '
                    'not started by then. A rule that keeps hitting its cap is usually broader '
                    'than meant - Coming up shows what it picked.', 'edit-search'))
    if state == STATE_PAUSED:
        out.append(('info', 'Paused.',
                    'It schedules nothing new.'
                    + (f' The {counted(scheduled, "recording")} it already scheduled still '
                       'record.' if scheduled else '')
                    + ' Resuming checks the guide at once.', 'resume'))
    if state == STATE_NEW:
        out.append(('info', 'Not checked yet.',
                    ('Its first check is waiting: ' + wait + '. It runs as soon as that '
                     'finishes, and this page shows what it scheduled.') if wait else
                    'Its first check runs at the latest within the hour, and this page shows '
                    'what it scheduled.', ''))
    if state in (STATE_ON, STATE_CAP):
        reach = rule.last_guide_reach
        if reach is None or reach - now < auto_rules.GUIDE_REACH_MIN:
            head = ('The guide this rule searches is empty.' if reach is None else
                    'The guide this rule searches ends '
                    f'{format_local(reach, "day_datetime", tz=tz, h24=h24)}.')
            out.append(('warn', head,
                        'It cannot schedule anything the guide does not list yet'
                        + (', and automatic sync is off on every account.' if not sync_on
                           else '. The next account sync adds more.'), ''))
    return out


# ---------------------------------------------------------------------------
# A rule that names a league (DESIGN-sports-data.md 10, dev/changelog/1490, mockup 52)
# ---------------------------------------------------------------------------

#: Expected games shows a game until this long after its start.
GAMES_SHOWN_PAST = timedelta(hours=2)


def _game_line(game, airing, reason, league_name) -> dict:
    from .auto_rules_sports import AIRING_WORDS
    where = ', '.join(x for x in (game.venue, game.city) if x)
    facts = ', '.join(x for x in (where, f'{league_name} {game.season}'.strip()) if x)
    air = AIRING_WORDS.get(airing, '')
    tip = f'{game.title}.\nFrom TheSportsDB: {facts}.' + (f'\n{reason}' if reason else '') \
        + (f'\nAiring: {air}.' if air else '')
    return {'title': game.title, 'airing': air, 'tip': tip}


def _game_when(game, now, tz, h24) -> dict:
    """When, as the league page writes it, and a moved game's old time with when it moved.
    TheSportsDB never moves a recording (DESIGN-sports-data.md 10), and the tooltip says so."""
    from .sports_view import event_when
    from .tz_utils import day_label, format_local
    shim = _EventShim(game)
    day, clock = event_when(shim, now, tz, h24)
    out = {'day': day, 'time': clock or 'Time not listed', 'was': '', 'was_tip': ''}
    if game.matchup and game.previous_start is not None and game.start is not None:
        was = format_local(game.previous_start, 'clock', tz=tz, h24=h24)
        if day_label(game.previous_start, now, tz) != day:
            was = f'{day_label(game.previous_start, now, tz)} {was}'
        moved = (f' on {day_label(game.start_changed_at, now, tz)}, '
                 f'{format_local(game.start_changed_at, "clock", tz=tz, h24=h24)}'
                 if game.start_changed_at else '')
        out['was'] = f'was {was}'
        out['was_tip'] = (f'Moved.\nTheSportsDB moved it{moved}, from {was} to {clock}.\n'
                          'A recording this rule made follows the time its league goes by, which is set on '
                          'Sports.')
    return out


class _EventShim:
    """A Game read the way sports_view's helpers read a SportsEvent."""

    def __init__(self, game):
        self.start_at = game.start
        self.local_date = game.local_date
        self.home_team_id = game.home_id
        self.away_team_id = game.away_id


def _recordable(rule, scope, games, cfg, recordable_pick):
    """`game -> bool`: would this rule record the game from an event channel, asked exactly as the
    engine asks it (auto_rules.recordable_pick over the rule's search). None when it does not record
    from event channels. A search that no longer parses answers by the pick alone."""
    if not scope.event_channels:
        return None
    from .auto_rules_sports import event_pick
    from .channel_search import SearchContext, SearchStateError
    try:
        state = auto_rules.parse_search(rule.search_params)
    except SearchStateError:
        return lambda g: event_pick(games, g)[0] is not None
    ctx = SearchContext.build(cfg)
    return lambda g: recordable_pick(games, g, state, ctx) is not None


def _rule_cell(game, rows, games, where, unrecordable, search_url, scope, rule_id, now,
               recordable=None) -> dict:
    """What this rule is doing about one game. `rows` are the rule's ledger entries for its
    listings, each with the recording status it names. Every state is named."""
    picks = [e for e in rows if e['action'] == RULE_MATCH_SCHEDULED and e['rec_live']]
    if picks:
        first = picks[0]
        if first.get('event'):
            badge = ('b-warn', 'Scheduled, unconfirmed') if first.get('unconfirmed') else first['badge']
            how = ("at TheSportsDB's time: its name gives no time zone" if first.get('unconfirmed')
                   else 'at the time its name gives')
            return {'badge': badge, 'subs': [f'From the event channel "{first["where"]}", {how}.']}
        subs = [f'"{first["title"]}" on {first["where"]}, {first["day"]}, {first["time"]}.']
        if len(picks) > 1:
            subs.append((f'And {counted(len(picks) - 1, "more recording")} of it, from listings '
                         'the first does not cover.', 'warned'))
        return {'badge': first['badge'], 'subs': subs}
    held = [h for h in games.held.get(game.id, ()) if h.status in _held_statuses()]
    if held:
        h = held[0]
        where = f' on {h.where}' if h.where else ''
        if h.rule_id == rule_id:
            from .fmt_utils import rec_status_display
            _s, _e, cls, label, _pulse = rec_status_display(h.status)
            return {'badge': (cls, label), 'subs': [f'"{h.title}"{where}.']}
        return {'badge': ('b-abort', 'Has a recording'),
                'subs': [f'"{h.title}"{where}, made outside this rule.']}
    if rows:
        lead = rows[0]
        text = ''.join(t for t, _cls in lead['detail'])
        return {'badge': lead['badge'], 'subs': [text] if text else []}
    if game in unrecordable:
        minutes = max(0, int((game.start - now).total_seconds() // 60))
        soon = counted(minutes // 60, 'hour') if minutes >= 120 else counted(minutes, 'minute')
        return {'badge': ('b-fail', 'Nothing to record'),
                'subs': [f'Starts in {soon}. This rule cannot record it unless a listing or an event '
                         'channel appears.']}
    if where['state'] == 'found':
        return {'badge': ('b-warn', 'Not recorded'),
                'subs': [f'This rule\'s search finds none of its listings, {where["text"][0].lower()}'
                         f'{where["text"][1:]}.', ('search', search_url)]}
    if where['state'] == 'all_wrong':
        return {'badge': ('b-abort', 'Waiting'),
                'subs': ['Every listing of it was taken off the game, with Remove or from a play on IPTV Output.']}
    if where['state'] == 'names' and scope.event_channels:
        from .auto_rules_sports import event_pick
        pick, why = event_pick(games, game)
        if pick is None:
            return {'badge': ('b-abort', 'Not scheduled'),
                    'subs': [f'{why} If the guide lists it, this rule\'s search decides.']}
        if recordable is not None and not recordable(game):
            return {'badge': ('b-abort', 'Not scheduled'),
                    'subs': ['Its event channel or its start is outside this rule\'s account, day or '
                             'time filters.']}
        return {'badge': ('b-abort', 'Waiting'), 'subs': ['Scheduled from its event channel at the next check.']}
    if where['state'] == 'names' and not scope.event_channels:
        return {'badge': ('b-abort', 'Waiting'),
                'subs': ['Only an event channel names it so far, and this rule does not record from event '
                         'channels. Once the guide lists it, this rule\'s search decides.']}
    if where['state'] in ('later', 'unchecked', 'names', 'names_wrong'):
        return {'badge': ('b-abort', 'Waiting'),
                'subs': ['The guide does not list it yet. Once it does, this rule\'s search decides.']}
    if where['state'] == 'missing':
        return {'badge': ('b-abort', 'Waiting'),
                'subs': ['Nothing in your guide lists it, so there is nothing to record yet.']}
    raise ValueError(f'unknown where-it-is-on state {where["state"]!r}')


def _held_statuses():
    """What counts as holding a game: the engine's own spoken-for statuses, never a second list."""
    return set(auto_rules._spoken_for())


def _sports_context(rule, scope, pairs, search_url, cfg, now, tz, h24):
    """The game line on each Coming up row, the Expected games card and the unrecordable-games
    notice, for a rule that names a league. A fixed handful of queries."""
    from . import sports_match, sports_words
    from .auto_rules_sports import START_FROM_TSDB, GameIndex
    from .database import SportsEvent, SportsLeague, SportsState
    from .sports_data import _settings as sports_settings
    from .sports_view import _guide_cell
    horizon = sports_settings(cfg)['horizon_days']
    league = db.session.get(SportsLeague, scope.league_id)
    league_name = league.name if league is not None else ''
    games = GameIndex.load([scope.league_id], now, horizon)
    one, many = games.words(scope.league_id)
    by_tsdb = {g.tsdb_id: g for g in games.games.values()}
    for m, e in pairs:
        if m.sports_event_tsdb_id:
            # A game recorded from an event channel is found by the game, not by a listing.
            game, airing = by_tsdb.get(m.sports_event_tsdb_id), SPORTS_AIRING_UNKNOWN
            e['sub'] = 'From an event channel'
            e['event'] = True
            e['unconfirmed'] = m.sports_start_from == START_FROM_TSDB
        else:
            game, airing = games.listing_game(m.title_key, m.episode_key, m.program_start_time, scope)
        e['game'] = _game_line(game, airing, games.reasons.get(game.id), league_name) if game else None
        e['game_id'] = game.id if game else None

    shown = [g for g in games.in_scope(scope)
             if (g.start or datetime.combine(g.local_date, datetime.min.time())) >= now - GAMES_SHOWN_PAST]
    ids = [g.id for g in shown]
    events = {e.id: e for e in SportsEvent.query.filter(SportsEvent.id.in_(ids))} if ids else {}
    counts = sports_match.game_counts(ids)
    names = sports_match.name_counts(ids)
    state = db.session.get(SportsState, 1)
    checked_at = state.last_match_at if state is not None else None
    guide_end = db.session.query(func.max(EPGEntry.start_time)).scalar()
    from .auto_rules import recordable_pick, unrecordable_games, unrecordable_reason
    held_ok = _held_statuses()
    recordable = _recordable(rule, scope, games, cfg, recordable_pick)
    unrecordable = unrecordable_games(games, scope, now, lambda h: h.status in held_ok, recordable)
    by_game = {}
    for _m, e in sorted(pairs, key=lambda p: (p[1]['start'], p[1]['id'])):
        if e.get('game_id'):
            by_game.setdefault(e['game_id'], []).append(e)
    # ESPN's networks on every expected game, words that never pick a channel (dev/changelog/2091).
    from .sports_espn import networks_for
    nets = networks_for(list(events.values()), {league.id: league} if league is not None else {}, cfg)
    rows = []
    for g in shown:
        where = _guide_cell(events[g.id], counts.get(g.id), names.get(g.id), checked_at, guide_end, now, tz)
        rows.append({
            'when': _game_when(g, now, tz, h24),
            'title': g.title,
            'venue': ', '.join(x for x in (g.venue, g.city) if x),
            'postponed': g.postponed,
            'where': where,
            'networks': nets.get(g.id),
            'rule': _rule_cell(g, by_game.get(g.id, []), games, where, unrecordable, search_url,
                               scope, rule.id, now, recordable),
        })
    if league is not None and sports_match.league_trusted(league):
        trust = (f'They matched your guide on {league.trust_agreed} of the last {league.trust_sample} '
                 f'{league_name} {many}.')
    else:
        trust = (f'ChannelBin has not checked enough {league_name} {many} against your guide to rely '
                 'on them yet.')
    return {
        'one': one, 'many': many, 'a_one': sports_words.a(one),
        'rows': rows, 'horizon': horizon, 'trust': trust, 'event_channels': scope.event_channels,
        'league_url': url_for('sports.league_page', league_id=scope.league_id) if league else None,
        'unrecordable': [(g.title, _game_when(g, now, tz, h24)) for g in unrecordable],
        'unrecordable_reason': (unrecordable_reason(unrecordable, scope, games) if unrecordable else ''),
    }


def page_context(rule_id, *, hist='all', shown=HISTORY_PAGE, now=None):
    """Everything templates/rule_detail.html renders, or None for a rule that does not
    exist. `hist` and `shown` are History's filter and how many of its rows to show."""
    from .config import load_config
    from .scheduler import auto_rule_next_check
    from .tz_utils import ago, day_label, format_local, get_display_tz, is_24h
    rule = db.session.get(AutoRule, rule_id)
    if rule is None:
        return None
    now = now or datetime.utcnow()
    tz, h24 = get_display_tz(), is_24h()
    cfg = load_config()
    default_cap = auto_rules.default_cap(cfg)
    keep_days = int(((cfg.get('auto_scheduling') or {}).get('history_keep_days')) or 0)
    scheduled = auto_rules.scheduled_counts([rule_id]).get(rule_id, 0)
    profile = _profile_name(rule)
    described = _searches([rule], tz, h24, with_gone=True).get(rule_id)
    urls = search_urls(rule.id, rule.search_params)
    sync_on = db.session.query(Account.id).filter(Account.sync_enabled.is_(True)).first()

    rows, recs, names = _ledger_rows([rule_id])
    pairs = [(m, ledger_entry(m, recs.get(m.recording_id), names, now=now, tz=tz, h24=h24))
             for m in rows]
    live = _held_statuses()
    for m, e in pairs:
        rec = recs.get(m.recording_id)
        e['rec_live'] = rec is not None and rec.status in live and not rec.gave_up_reason
    entries = [e for _m, e in pairs]
    from .auto_rules_sports import about_text, league_has_sessions, scope_of
    scope = scope_of(rule)
    about = about_text(rule) if scope else None
    sports = _sports_context(rule, scope, pairs, urls[0], cfg, now, tz, h24) if scope else None
    coming = sorted((e for e in entries if e['start'] > now), key=lambda e: (e['start'], e['id']))
    aired = sorted((e for e in entries if e['start'] <= now),
                   key=lambda e: (e['start'], e['id']), reverse=True)
    cap_waiting = sum(1 for e in coming if e['action'] == RULE_MATCH_SKIPPED_CAP)
    state = rule_state(rule, cap_waiting)
    cls, label, _edge = STATE_UI[state]
    wait = first_check_wait() if state == STATE_NEW else None
    cap = _cap_of(rule, default_cap)
    nxt = next((e for e in coming if e['scheduled']), None)

    hist = history_filter.pick(hist, HISTORY_FILTERS)
    chips, filtered = history_filter.apply(
        aired, lambda e: e['bucket'], HISTORY_FILTERS, hist,
        lambda key: url_for('auto_rules.rule_page', rule_id=rule_id, hist=key))
    shown = max(HISTORY_PAGE, min(int(shown or HISTORY_PAGE), len(filtered) or HISTORY_PAGE))

    next_check_at = None if not rule.enabled else auto_rule_next_check()
    if not rule.enabled:
        next_check = 'None while paused'
    elif state == STATE_NEW and wait:
        next_check = f'When that finishes ({wait})'
    elif next_check_at is not None:
        next_check = (f'{day_label(next_check_at, now, tz)}, '
                      f'{format_local(next_check_at, "clock", tz=tz, h24=h24)}')
    else:
        next_check = 'Within the hour'

    if state == STATE_NEW:
        reach_text = 'Not measured yet'
    elif rule.last_guide_reach is not None:
        reach_text = format_local(rule.last_guide_reach, 'day_datetime', tz=tz, h24=h24)
    elif state == STATE_BROKEN:
        reach_text = '-'
    else:
        reach_text = 'Nothing listed'

    return {
        'rule': {
            'id': rule.id, 'name': rule.name, 'enabled': bool(rule.enabled),
            'search_url': urls[0], 'edit_search_url': urls[1], 'profile_id': rule.profile_id,
            'skip_repeats': bool(rule.skip_repeats), 'limit_count': rule.limit_count,
            'limit_window_hours': rule.limit_window_hours, 'max_upcoming': rule.max_upcoming,
            'scheduled': scheduled,
        },
        'state': state,
        'badge': (cls, label),
        'badge_tip': _state_tip(state, rule, scheduled, cap, cap_waiting, wait, now),
        'lead': _lead(rule, profile, about),
        'added': format_local(rule.created_at, 'date', tz=tz, h24=h24),
        'changed': (format_local(rule.updated_at, 'date', tz=tz, h24=h24)
                    if rule.updated_at and rule.created_at
                    and rule.updated_at - rule.created_at > timedelta(seconds=1) else None),
        'notices': _game_notices(sports) + _notices(state, rule, scheduled, cap, cap_waiting, wait,
                                                    now, tz, h24, sync_on is not None),
        'action_message': _action_message(
            state, scheduled, cap, cap_waiting,
            f'{nxt["day"]}, {nxt["time"]}' if nxt else None),
        'search': described,
        'dialog': dialog_data(rule, described, urls[1]),
        'settings': settings_items(rule, profile, default_cap, about,
                                   sessions=bool(about) and league_has_sessions(rule.sports_league_id)),
        'about': about,
        'sports': sports,
        'sections': sections_for(rule),
        'checks': {
            'last': ago(rule.last_evaluated_at, now, none_value='Never'),
            'last_at': format_local(rule.last_evaluated_at, 'day_datetime', none_value='',
                                    tz=tz, h24=h24),
            'next': next_check,
            'reach': reach_text,
            'kept': f'{keep_days:,} days' if keep_days else 'Forever',
        },
        'coming': coming,
        'history': filtered[:shown],
        'history_total': len(aired),
        'history_more': max(0, len(filtered) - shown),
        'history_filter': hist,
        'history_shown': shown,
        'history_page': HISTORY_PAGE,
        'history_filters': chips,
        'keep_days': keep_days,
    }
