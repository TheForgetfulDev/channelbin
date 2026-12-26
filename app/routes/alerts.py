"""
Alert center routes.

GET  /alerts                    - Alert center page
GET  /api/alerts                - JSON list (?unread_only=1 &limit=N &include_dismissed=1)
GET  /api/alerts/unread_count   - {count, error_count, warn_count}
POST /api/alerts/<id>/read      - Mark one alert read
POST /api/alerts/read_all       - Mark all unread alerts read
POST /api/alerts/<id>/dismiss   - Dismiss (hide) one alert
POST /api/alerts/dismiss_all    - Dismiss all read alerts
POST /api/alerts/<id>/ignore    - Hide alerts like this one ({scope: 'like'}, the default) or
                                  every alert of its kind ({scope: 'kind'})
GET  /alerts/ignored            - The Alerts page's Hidden tab
POST /api/alerts/ignored/<id>/remove - Show alerts like one again (remove the pattern)
POST /api/alerts/kinds/<type>/show   - Show a hidden kind again
"""
import re
import zlib
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, render_template, request, url_for
from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError

from ..json_numbers import whole_number
from .. import db
from ..alerts import (ALERT_TYPES, HIDDEN_FROM_ALERT, SELF_CLEARING_ALERT_TYPES,
                      SEVERITY_CHIPS, SEVERITY_ORDER, hidden_kinds, is_self_clearing,
                      normalize_alert_title, set_kind_shown)
from ..channel_search import OTHER_NEW, OTHER_REMOVED
from ..database import Alert, IgnoredAlertPattern
from ..config import load_config
from ..db_utils import retry_on_locked
from ..tz_utils import format_local, get_display_tz, is_24h

alerts_bp = Blueprint('alerts', __name__)

#: alert_type -> the channel-search `other` filter value its deep link lands on.
_LIFECYCLE_ALERT_OTHER_VALUE = {
    'SYNC_CHANNELS_NEW': OTHER_NEW,
    'SYNC_CHANNELS_MISSING': OTHER_REMOVED,
}

#: How long an alert the app took down stays on the Alerts page's default view. A badge that
#: came and went during a stall is otherwise gone without a trace by the time anyone opens the
#: page (dev/changelog/1293).
CLEARED_RECENTLY = timedelta(hours=24)

_OD_JOB_SOURCE_RE = re.compile(r'^od_job_(\d+)$')
_ACCOUNT_SYNC_SOURCE_RE = re.compile(r'^account_sync(?:_retry)?_(\d+)$')


def _resolve_alert_link(a: Alert) -> tuple[str, str] | None:
    """Resolve the single most useful deep link for an alert, or None when nothing
    addressable applies (e.g. a bare subsystem name like 'postprocessor').

    This is the one place an alert becomes a URL - every surface that shows an alert
    (the /alerts page, /api/alerts, the top bar's bell) reads through here
    rather than re-parsing `a.source` itself, per the existing "parsed here, not in the
    template" precedent this replaces (`_channel_lifecycle_alert_link`).

    The label names the destination and every surface trails it with `→` (DESIGN.md §4's
    forward jump-off), so it is a noun, never a "View X" verb (dev/changelog/924).

    Checked in priority order, each one a known shape produced by app/*.py's
    create_alert() call sites:
      1. `a.recording_id` - exact, not parsed, always wins.
      2. SYNC_CHANNELS_NEW/MISSING's `account:<id>:channels-*` - today's filtered
         channel-browser special case.
      3. `group:<id>:...` (GROUP_FORMAT_MISMATCH) -> the group.
      4. `account:<id>:...` (every other SYNC_*/PROVIDER_* standing alert, over-limit,
         url-drift, ...) -> the account.
      5. `provider-lineup:<id>` (a lineup's refresh failed, an account became a lineup) -> the
         lineup, on its Activity tab; `lineup-conversion:<id>` (an account could not be turned
         into one) -> the Accounts page, which says where it is.
      6. `search-index:<name>` (SEARCH_INDEX_REBUILD_FAILED) -> Maintenance.
      7. `od_job_<id>` (on-demand JOB_SKIPPED / HEALTH_CHECK_COMPLETE) -> the job.
      8. `account_sync(_retry)?_<id>` (the two JOB_SKIPPED paths with no recording_id) ->
         the account.
    All parsing is defensive (digit checks, anchored regexes) rather than assuming the
    shape never changes.
    """
    if a.recording_id is not None:
        return url_for('recordings.recording_detail', recording_id=a.recording_id), 'Recording'

    if not a.source:
        return None
    parts = a.source.split(':')

    other_value = _LIFECYCLE_ALERT_OTHER_VALUE.get(a.alert_type)
    if other_value is not None and len(parts) == 3 and parts[0] == 'account' and parts[1].isdecimal():
        return (url_for('channels.channel_browser', **{'f.other': other_value, 'f.acct': parts[1]}),
                'Search')

    if len(parts) >= 2 and parts[1].isdecimal():
        if parts[0] == 'group':
            return url_for('channel_groups.group_detail', group_id=int(parts[1])), 'Merged channel'
        if parts[0] == 'account':
            return url_for('accounts.account_detail', account_id=int(parts[1])), 'Account'

        if parts[0] == 'provider-lineup':
            return url_for('providers.lineup_page', lineup_id=int(parts[1]), tab='activity'), 'Lineup'
        if parts[0] == 'lineup-conversion':
            return url_for('accounts.accounts_list'), 'Accounts'

    if parts[0] == 'search-index':
        return url_for('system.maintenance'), 'Maintenance'

    m = _OD_JOB_SOURCE_RE.match(a.source)
    if m:
        return url_for('channel_tests.on_demand_job_detail', job_id=int(m.group(1))), 'Health check'

    m = _ACCOUNT_SYNC_SOURCE_RE.match(a.source)
    if m:
        return url_for('accounts.account_detail', account_id=int(m.group(1))), 'Account'

    return None


def _is_active_problem(a: Alert) -> bool:
    """True if this row belongs under the Alerts page's "Active alerts" card.

    Both halves matter. The TYPE has to be one the app dismisses by itself, or nothing
    would ever take the row out of a card that offers no Dismiss. And the ROW has to still
    be standing: a dismissed alert is by definition no longer describing the condition it
    was raised for, so one reached through ?include_dismissed=1 is history and belongs
    under Past (dev/changelog/932).

    This is the one place the question is answered - the page partitions on it and the two
    dismiss routes refuse on it, and a second copy of the rule is how the card's contents
    and its no-Dismiss promise would drift apart.
    """
    return a.dismissed_at is None and is_self_clearing(a.alert_type)


def _alert_to_dict(a: Alert, tz, h24: bool) -> dict:
    def _fmt(dt):
        return format_local(dt, 'iso_datetime', none_value=None, tz=tz, h24=h24)

    link = _resolve_alert_link(a)
    return {
        'id':          a.id,
        'alert_type':  a.alert_type,
        'severity':    a.severity,
        'title':       a.title,
        'body':        a.body,
        'source':      a.source,
        'recording_id': a.recording_id,
        'created_at':  _fmt(a.created_at),
        'read_at':     _fmt(a.read_at),
        'dismissed_at': _fmt(a.dismissed_at),
        'cleared_by_app': bool(a.cleared_by_app),
        'is_unread':   a.read_at is None,
        'self_clearing': is_self_clearing(a.alert_type),
        'is_active_problem': _is_active_problem(a),
        'link':        link[0] if link else None,
        'link_label':  link[1] if link else None,
    }


def alert_signature() -> str:
    """A short string that changes whenever anything the Alerts page shows could have.
    /api/nav-status carries it and /alerts renders the one its cards were read at, so the
    page knows when to re-render itself (dev/changelog/1131).

    One part per way a row changes, because each is invisible to the others:
      max(created_at)   a new alert, and a standing alert re-raised IN PLACE - accounts.py
                        rewrites the open row's title, body and created_at and clears
                        read_at, so neither its id nor the table's size moves
      max(read_at)      Mark read / Mark all read, from any surface
      max(dismissed_at) a dismiss, or a problem clearing itself
      count(*)          the retention prune deleting dismissed rows (never the newest ones)
      patterns          Hide alerts like this, and showing a pattern's alerts again
      hidden kinds      a kind hidden or shown whole, which the page draws (the Hidden chip,
                        the Hidden tile, the tab count) and only config.yaml records
                        (dev/changelog/2135); the kinds themselves, so the signature is the
                        same for two apps that hold the same answers
    No max(id): every writer stamps created_at with the current time, so it adds nothing.
    One aggregate over a table the prune keeps small, on every nav poll of every page."""
    patterns = db.session.query(func.count(IgnoredAlertPattern.id)).scalar_subquery()
    count, created, read, dismissed, hidden = db.session.query(
        func.count(Alert.id), func.max(Alert.created_at),
        func.max(Alert.read_at), func.max(Alert.dismissed_at), patterns).one()
    kinds = zlib.crc32(','.join(sorted(k['type'] for k in hidden_kinds(load_config()))).encode())
    return '|'.join('' if v is None else str(v)
                    for v in (count, created, read, dismissed, hidden, kinds))


def head_context(cfg) -> dict:
    """What the Alerts page's header and tab strip say on each of its three tabs (Alerts, Hidden,
    Notifications): the unread count, how many of those need you (the bell's count, never
    INFO), and how many things are hidden. Two counting queries and the config already loaded."""
    counts = _unread_severity_counts()
    return {'unread': counts['count'],
            'need': counts['error_count'] + counts['warn_count'],
            'hidden': IgnoredAlertPattern.query.count() + len(hidden_kinds(cfg))}


def _alert_page_context(include_dismissed: bool, open_id) -> dict:
    """The Alerts tab's cards, numbers and row facts, read once per render."""
    # Read before the rows: a change landing between the two then makes the next poll
    # re-render once more, where the other order would leave that change unseen.
    alert_sig = alert_signature()
    q = Alert.query.order_by(Alert.created_at.desc())
    if not include_dismissed:
        q = q.filter(Alert.dismissed_at.is_(None))
    alerts = q.limit(500).all()
    # Its own query in both views: the default view loads no dismissed rows at all, and
    # with them included a cleared row is listed here rather than a second time under Past.
    cleared_alerts = Alert.query.filter(
        Alert.cleared_by_app.is_(True),
        Alert.dismissed_at >= datetime.utcnow() - CLEARED_RECENTLY,
    ).order_by(Alert.dismissed_at.desc()).limit(100).all()
    cleared_ids = {a.id for a in cleared_alerts}
    # Partitioned in Python off a frozenset lookup rather than as two queries: the rows are
    # already loaded, and a second query here would be one more per page for no new data
    # (CLAUDE.md, no hidden I/O in per-row loops - tests/test_scaling_pages.py measures it).
    active_alerts, past_alerts = [], []
    for a in alerts:
        if a.id in cleared_ids:
            continue
        (active_alerts if _is_active_problem(a) else past_alerts).append(a)
    cfg = load_config()
    head = head_context(cfg)
    kinds = hidden_kinds(cfg)
    return {
        'active_alerts': active_alerts, 'past_alerts': past_alerts,
        'cleared_alerts': cleared_alerts, 'include_dismissed': include_dismissed,
        'head': head, 'open_id': open_id,
        'alert_links': {a.id: _resolve_alert_link(a) for a in alerts + cleared_alerts},
        'alert_sig': alert_sig,
        'type_labels': {k: v['label'] for k, v in ALERT_TYPES.items()},
        'hidden_types': frozenset(k['type'] for k in kinds),
        'hidden_patterns': head['hidden'] - len(kinds), 'hidden_kinds_n': len(kinds),
        'sev_chips': SEVERITY_CHIPS, 'sev_order': SEVERITY_ORDER,
        # The page says how long a "not capturing" alert outlives the stream's return; the
        # watchdog clears it on this same key.
        'early_fail_window': cfg['watchdog']['early_fail_window_seconds'],
    }


@alerts_bp.route('/alerts')
def alert_center():
    """The Alerts tab (design/standard.md 4.5, mockup 106, dev/changelog/2135). `?open=<id>` is
    the bell's Show details: that alert's details start open, and a dismissed one brings the
    dismissed alerts in with it so it is on the page."""
    include_dismissed = request.args.get('include_dismissed') == '1'
    open_id = request.args.get('open', type=whole_number)
    if open_id is not None and not include_dismissed:
        target = db.session.get(Alert, open_id)
        include_dismissed = bool(target and target.dismissed_at is not None)
    return render_template('alerts.html', tab='alerts',
                           **_alert_page_context(include_dismissed, open_id))


#: The most alerts one read returns, and how many when the caller does not say.
ALERTS_LIMIT_MAX = 500
ALERTS_LIMIT_DEFAULT = 100


def alert_rows(unread_only: bool = False, include_dismissed: bool = False,
               limit: int = ALERTS_LIMIT_DEFAULT) -> list:
    """Alerts newest first, as `/api/alerts` returns them - the one query behind that route
    and the MCP server's `alerts` tool (app/mcp_tools.py)."""
    limit = max(1, min(limit, ALERTS_LIMIT_MAX))
    q = Alert.query.order_by(Alert.created_at.desc())
    if not include_dismissed:
        q = q.filter(Alert.dismissed_at.is_(None))
    if unread_only:
        q = q.filter(Alert.read_at.is_(None))
    tz, h24 = get_display_tz(), is_24h()
    return [_alert_to_dict(a, tz, h24) for a in q.limit(limit).all()]


@alerts_bp.route('/api/alerts')
def api_alerts():
    return jsonify(alert_rows(
        unread_only=request.args.get('unread_only') == '1',
        include_dismissed=request.args.get('include_dismissed') == '1',
        limit=request.args.get('limit', ALERTS_LIMIT_DEFAULT, type=whole_number)))


#: The bell's order: the worst first, then the newest. INFO comes last and is never counted.
_BELL_SEVERITY_RANK = {'CRIT': 0, 'ERROR': 1, 'WARN': 2, 'INFO': 3}
#: How many unread alerts the bell lists; its foot links to the rest on the Alerts page.
BELL_ROWS = 8
#: What the nav's red count covers; WARN is the yellow one.
_RED_SEVERITIES = ('CRIT', 'ERROR')


def _unread_severity_counts():
    """Unread alerts, counted once per severity in one query.

    `count` is every unread alert, INFO included - the Alerts page's "N unread" and Home
    Assistant's `unread_count` mean that. `error_count` and `warn_count` are the nav's red
    and yellow counts, which never include INFO."""
    by_severity = dict(
        db.session.query(Alert.severity, func.count(Alert.id))
        .filter(Alert.read_at.is_(None), Alert.dismissed_at.is_(None))
        .group_by(Alert.severity).all())
    return {
        'count': sum(by_severity.values()),
        'error_count': sum(by_severity.get(s, 0) for s in _RED_SEVERITIES),
        'warn_count': by_severity.get('WARN', 0),
    }


def _summary_alert_dict(a: Alert) -> dict:
    # The age is rendered server-side for both of its consumers, not in the browser from
    # `created_at`: that key is naive UTC with no offset on it, which JS Date() reads as
    # LOCAL time, so a browser-side age would be wrong by the viewer's UTC offset.
    from .recordings import time_ago_filter

    link = _resolve_alert_link(a)
    return {'id': a.id, 'severity': a.severity, 'title': a.title, 'body': a.body,
            'created_at': a.created_at.isoformat(),
            'created_label': format_local(a.created_at),
            # The bell's row is narrow, so it gets the compact spelling and the age;
            # Home Assistant's `latest` reads the full one.
            'created_short': format_local(a.created_at, 'short_datetime'),
            'created_age': time_ago_filter(a.created_at),
            'is_active_problem': _is_active_problem(a),
            'alert_type': a.alert_type,
            'type_label': ALERT_TYPES.get(a.alert_type, {}).get('label', a.alert_type),
            'severity_word': SEVERITY_CHIPS.get(a.severity, (a.severity,))[0],
            'severity_cls': SEVERITY_CHIPS.get(a.severity, (None, 'b-neutral'))[1],
            'link': link[0] if link else None, 'link_label': link[1] if link else None}


def _unread_alert_summary():
    """The nav's alert payload: the unread counts plus the bell's list (design/standard.md
    §4.16, dev/changelog/1964).

    `items` are the first BELL_ROWS unread alerts, the most severe first and the newest within
    a severity, INFO last: showing the newest first let a routine note sit above four unread
    errors (dev/changelog/923). Each carries where it opens: its subject when
    _resolve_alert_link() names one, else itself on the Alerts page; and `details`, itself on
    the Alerts page with its details open, which the row's Show details opens
    (dev/changelog/2135)."""
    summary = _unread_severity_counts()
    rows = (Alert.query
            .filter(Alert.read_at.is_(None), Alert.dismissed_at.is_(None))
            .order_by(case(_BELL_SEVERITY_RANK, value=Alert.severity, else_=len(_BELL_SEVERITY_RANK)),
                      Alert.created_at.desc(), Alert.id.desc())
            .limit(BELL_ROWS).all())
    items = []
    for a in rows:
        d = _summary_alert_dict(a)
        d['details'] = url_for('alerts.alert_center', open=a.id) + f'#alert-{a.id}'
        if not d['link']:
            d['link'] = d['details']
            d['link_label'] = 'Alerts'
        items.append(d)
    summary['items'] = items
    return summary


def _latest_unread_alert():
    """The newest unread alert of any severity, for Home Assistant's `latest`. Deliberately
    not the bell's first row: that key is an API, and it has always meant the newest one."""
    a = (Alert.query.filter(Alert.read_at.is_(None), Alert.dismissed_at.is_(None))
         .order_by(Alert.created_at.desc(), Alert.id.desc()).first())
    return _summary_alert_dict(a) if a else None


@alerts_bp.route('/api/alerts/unread_count')
def api_unread_count():
    return jsonify(_unread_severity_counts())


@alerts_bp.route('/api/alerts/<int:alert_id>/read', methods=['POST'])
@retry_on_locked()
def api_mark_read(alert_id):
    alert = db.session.get(Alert, alert_id)
    if not alert:
        return jsonify({'error': 'Not found'}), 404
    if alert.read_at is None:
        alert.read_at = datetime.utcnow()
        db.session.commit()
    return jsonify({'success': True})


@alerts_bp.route('/api/alerts/read_all', methods=['POST'])
@retry_on_locked()
def api_read_all():
    now = datetime.utcnow()
    Alert.query.filter(Alert.read_at.is_(None)).update({'read_at': now})
    db.session.commit()
    return jsonify({'success': True})


@alerts_bp.route('/api/alerts/<int:alert_id>/dismiss', methods=['POST'])
@retry_on_locked()
def api_dismiss(alert_id):
    alert = db.session.get(Alert, alert_id)
    if not alert:
        return jsonify({'error': 'Not found'}), 404
    # Refused here, not merely hidden in the template: a problem that is still happening
    # must not be dismissable, and the UI is not where that is enforced (CLAUDE.md,
    # enforcement lives server-side). The app takes this row away itself when the condition
    # clears, so dismissing it would only destroy the standing evidence for as long as it
    # stayed broken.
    if _is_active_problem(alert):
        return jsonify({'error': 'This problem is still happening, so it cannot be '
                                 'dismissed. It clears itself once it is fixed.'}), 409
    now = datetime.utcnow()
    if alert.read_at is None:
        alert.read_at = now
    if alert.dismissed_at is None:
        alert.dismissed_at = now
    db.session.commit()
    return jsonify({'success': True})


@alerts_bp.route('/api/alerts/dismiss_all', methods=['POST'])
@retry_on_locked()
def api_dismiss_all():
    now = datetime.utcnow()
    # A bulk action a guard does not cover is not a guard: "Dismiss all read" is the easiest
    # route there is to hiding every standing problem at once, so the still-happening rows
    # are excluded in the UPDATE itself. Open + self-clearing IS _is_active_problem, spelled
    # as SQL because this never loads the rows.
    Alert.query.filter(
        Alert.read_at.isnot(None),
        Alert.dismissed_at.is_(None),
        Alert.alert_type.notin_(tuple(SELF_CLEARING_ALERT_TYPES)),
    ).update({'dismissed_at': now}, synchronize_session=False)
    db.session.commit()
    return jsonify({'success': True})


@retry_on_locked()
def _get_or_create_ignored_pattern(alert_type, title):
    """One commit, with a self-contained duplicate fallback rather than a second
    sequential commit - the "each commit gets its own decorated closure" rule is about
    not re-running two conceptually separate writes on retry, not about never handling a
    constraint collision inline."""
    pattern_text = normalize_alert_title(title)
    existing = IgnoredAlertPattern.query.filter_by(
        alert_type=alert_type, title_pattern=pattern_text).first()
    if existing:
        return existing.id
    row = IgnoredAlertPattern(
        alert_type=alert_type, title_pattern=pattern_text,
        example_title=title[:255] if title else '', created_at=datetime.utcnow())
    db.session.add(row)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = IgnoredAlertPattern.query.filter_by(
            alert_type=alert_type, title_pattern=pattern_text).first()
        return existing.id if existing else None
    return row.id


@retry_on_locked()
def _dismiss_alert(alert_id):
    alert = db.session.get(Alert, alert_id)
    if not alert:
        return False
    now = datetime.utcnow()
    if alert.read_at is None:
        alert.read_at = now
    # An alert that already cleared itself keeps when it cleared: ignoring one from the
    # Cleared recently card must not restamp it as a fresh dismissal.
    if alert.dismissed_at is None:
        alert.dismissed_at = now
    db.session.commit()
    return True


@alerts_bp.route('/api/alerts/<int:alert_id>/ignore', methods=['POST'])
def api_ignore(alert_id):
    """Hide alerts like this (dev/changelog/2135). `scope` 'like' (the default) hides alerts
    with this one's words, a number aside, and dismisses this one; 'kind' hides every alert of
    its kind, keeping where the kind pushes for when it is shown again, and leaves the alerts
    already written where they are."""
    alert = db.session.get(Alert, alert_id)
    if not alert:
        return jsonify({'error': 'Not found'}), 404
    scope = (request.get_json(silent=True) or {}).get('scope', 'like')
    if scope == 'kind':
        if alert.alert_type not in ALERT_TYPES:
            return jsonify({'error': 'ChannelBin no longer knows this kind of alert.'}), 400
        alert_type = alert.alert_type
        set_kind_shown(alert_type, False, HIDDEN_FROM_ALERT)
        return jsonify({'success': True, 'alert_type': alert_type})
    if scope != 'like':
        return jsonify({'error': f'Unknown scope {scope!r}'}), 400
    pattern_id = _get_or_create_ignored_pattern(alert.alert_type, alert.title)
    _dismiss_alert(alert_id)
    return jsonify({'success': True, 'pattern_id': pattern_id})


@alerts_bp.route('/api/alerts/kinds/<alert_type>/show', methods=['POST'])
def api_show_kind(alert_type):
    """Show a kind hidden whole again: it shows on the Alerts page and pushes where it did."""
    if alert_type not in ALERT_TYPES:
        return jsonify({'error': 'Not found'}), 404
    set_kind_shown(alert_type, True)
    return jsonify({'success': True})


@alerts_bp.route('/alerts/ignored')
def ignored_alerts():
    """The Alerts page's Hidden tab: alerts hidden like one alert (the patterns) and the kinds
    hidden whole, each saying when and where (dev/changelog/2135)."""
    cfg = load_config()
    patterns = IgnoredAlertPattern.query.order_by(IgnoredAlertPattern.created_at.desc()).all()
    type_labels = {k: v['label'] for k, v in ALERT_TYPES.items()}
    return render_template('alerts_ignored.html', tab='hidden', head=head_context(cfg),
                           patterns=patterns, kinds=hidden_kinds(cfg), type_labels=type_labels)


@alerts_bp.route('/api/alerts/ignored/<int:pattern_id>/remove', methods=['POST'])
@retry_on_locked()
def api_remove_ignored_pattern(pattern_id):
    row = db.session.get(IgnoredAlertPattern, pattern_id)
    if not row:
        return jsonify({'error': 'Not found'}), 404
    db.session.delete(row)
    db.session.commit()
    return jsonify({'success': True})
