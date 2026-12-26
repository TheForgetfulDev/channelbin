"""EPG Manager: the one place to compare the EPG sources an account (or a provider's accounts)
reads and act on what they show (dev/changelog/1822, mockup 64 in dev/changelog/1727): the
sources side by side, what the EPG check found, the channels the sources disagree about, how
far ahead each guide runs, and the similarity scan (app/epg_similarity.py,
dev/changelog/1325).

The page is a shell: it boots with the accounts, providers and sources, and the script loads
one scope at a time from the JSON routes below, since a scorecard with its channels costs
about a second on prod's largest account.

It may change things (DESIGN-epg-sources.md §16), always as an action the user confirms and
always through the writer that already owns the change: a pin is set_source_override(), a
shared id is ignore_shared_id(), a name match is accept_name_matches(), a move is
move_source(). The routes here add only the bulk pin, which calls the one writer per
channel; the rest are the account routes the account page already uses.
"""
import json
from datetime import datetime, timedelta

from flask import Blueprint, abort, current_app, jsonify, render_template, request
from sqlalchemy import func, or_

from ..json_numbers import is_whole, whole_number
from .. import db
from ..database import (Account, Channel, ChannelGroup, ChannelGroupMember, EPGEntry,
                        EpgAlternateEntry, EpgScan, EpgScanLink, EpgScanSchedule,
                        EpgScanScheduleChannel, EpgSource, Provider, EPG_SCAN_RUNNING,
                        EPG_FINDING_SHARED_ID, EPG_STATUS_REFUSED)
from ..db_utils import retry_on_locked
from ..epg_scorecard import AGREE_OFFSET
from ..epg_similarity import latest_result, latest_scan, start_scan
from ..epg_sources import (CMP_DESCRIPTIONS, CMP_IDENTICAL, CMP_MOSTLY, CMP_NO_OVERLAP,
                           CMP_SHIFTED, CMP_UNRELATED, account_order_view, account_sources_view,
                           case_sensitive_matching, last_local_day, norm_key, of_sources,
                           provider_lists_view, refresh_busy_message, refreshing_source_names,
                           set_source_override, shared_ids, subscriptions_for, to_local_date,
                           unit_of, unit_order)
from ..config import load_config
from ..fmt_utils import counted, iso_or_none, plural
from ..tz_utils import date_label, format_local, get_display_tz, is_24h

epg_manager_bp = Blueprint('epg_manager', __name__)

PER_PAGE = 40
#: Channel names listed per schedule before "and N more".
NAMES_SHOWN = 4
#: How far ahead a channel's listings are shown side by side, per source.
PEEK_HOURS = 30
#: Channels pinned per commit: each pin moves the channel's listings between the two
#: tables, so a commit holds the write lock for a chunk, not for the whole request.
PIN_CHUNK = 50
#: The most channels one request may pin or clear.
PIN_MAX = 5000

# What a cluster is: every copy identical in every field, or the same programs at the
# same times with some field differing. A schedule in no cluster can still be listed
# for its links.
KIND_IDENTICAL = 'identical'
KIND_DETAILS = 'details'
KIND_RELATED = 'related'
KINDS = (KIND_IDENTICAL, KIND_DETAILS, KIND_RELATED)

# The compare-sources page's verdict words and badges (templates/channels/guide_compare.html),
# for the links; the vocabulary is epg_sources.CMP_*.
VERDICTS = {
    CMP_IDENTICAL: ('b-done', 'Identical where both list'),
    CMP_DESCRIPTIONS: ('b-done', 'Identical, descriptions differ'),
    CMP_MOSTLY: ('b-sched', 'Mostly the same'),
    CMP_SHIFTED: ('b-warn', 'Shifted'),
    AGREE_OFFSET: ('b-warn', 'Shifted'),   # the scorecard's word for a steady shift
    CMP_UNRELATED: ('b-fail', 'Unrelated'),
    CMP_NO_OVERLAP: ('b-abort', 'Nothing to compare'),
}

# The facets a copy can differ from its cluster's lead in, each a hash column of
# EpgScanSchedule, in the order they are named.
FACETS = (('h_titles', 'titles'), ('h_stops', 'end times'), ('h_subtitles', 'subtitles'),
          ('h_descriptions', 'descriptions'), ('h_extra', 'categories or ratings'))


def _case_sensitive() -> bool:
    return case_sensitive_matching(load_config())


# ── The page ─────────────────────────────────────────────────────────────────

@epg_manager_bp.route('/epg-manager')
def epg_manager():
    """The page shell and what every scope's picker needs, and what the list of accounts shows
    of each one: its color and how many things its To do tab will hold (its stored findings,
    one grouped read for every account, and a source it reads whose last refresh was refused).
    A fixed number of queries whatever the count of accounts, providers or sources."""
    accounts = Account.query.order_by(func.lower(Account.name), Account.id).all()
    ids = [a.id for a in accounts]
    orders = subscriptions_for(ids)
    visible = dict(db.session.query(Channel.account_id, func.count(Channel.id))
                   .filter(Channel.hidden.is_(False)).group_by(Channel.account_id))
    source_ids = {sid for order in orders.values() for sid in order}
    sources = (EpgSource.query.filter(EpgSource.id.in_(list(source_ids))).all()
               if source_ids else [])
    providers = Provider.query.order_by(func.lower(Provider.name), Provider.id).all()
    lists = provider_lists_view([p.id for p in providers])
    group_id = request.args.get('group_id', type=whole_number)
    group = db.session.get(ChannelGroup, group_id) if group_id else None
    if group_id and group is None:
        abort(404)
    from ..epg_scorecard import stored_findings
    scan = latest_scan()
    found = stored_findings(ids)
    refused = {s.id for s in sources if s.last_status == EPG_STATUS_REFUSED}
    boot = {
        'today': to_local_date(datetime.utcnow(), get_display_tz()).isoformat(),
        'accounts': [{'id': a.id, 'name': a.name, 'type': a.account_type or 'm3u',
                      'color': a.color,
                      'provider_id': a.provider_id, 'channels': visible.get(a.id, 0),
                      'sources': orders.get(a.id, []),
                      'todo': _todo_count(found.get(a.id, []), orders.get(a.id, []), refused)}
                     for a in accounts],
        'providers': [{'id': p.id, 'name': p.name,
                       'list': [e.get('name') for e in lists.get(p.id, []) if e.get('name')]}
                      for p in providers],
        'sources': {str(s.id): {'id': s.id, 'name': s.name, 'kind': s.kind,
                                'owner_account_id': s.owner_account_id,
                                'owner_provider_id': s.owner_provider_id,
                                'expires_on': iso_or_none(s.expires_on)}
                    for s in sources},
        'scope': {'account': request.args.get('account', type=whole_number),
                  'provider': request.args.get('provider', type=whole_number)},
        'tab': request.args.get('tab') or ('similar' if group else None),
        'group': {'id': group.id, 'name': group.name} if group else None,
        # The compare-sources page's verdict words, for the Channels badges and the scan's links.
        'verdicts': {k: list(v) for k, v in VERDICTS.items()},
    }
    return render_template('epg_manager.html', boot=boot,
                           running=scan is not None and scan.status == EPG_SCAN_RUNNING)


def _todo_count(found, source_ids, refused) -> int:
    """How many items an account's To do tab lists, as the page's script counts them: each stored
    finding, except that the same shared id found in several sources is one item (the tab merges
    it, `mergeShared()`), plus a source it reads whose last refresh was refused."""
    shared = {f.subject for f, _at in found if f.kind == EPG_FINDING_SHARED_ID}
    others = sum(1 for f, _at in found if f.kind != EPG_FINDING_SHARED_ID)
    return others + len(shared) + sum(1 for sid in source_ids if sid in refused)


# ── One account, one provider ────────────────────────────────────────────────

def _account_part(account, tz, now, schedule: dict, h24: bool) -> dict:
    """What the page shows of one account beside its scorecard: each source's row as the
    account page's Sources card has it (with its finding lines and games), the account's
    order, its stored findings and the sources whose last refresh was refused. `schedule`
    (the scheduler's jobs) and `h24` (a config read) are read once by the caller."""
    from ..accounts import refused_counts
    from ..epg_scorecard import finding_text, stored_findings
    from .accounts import source_findings_and_games
    rows = [r for r in account_sources_view(account.id, schedule, tz, now) if r['subscribed']]
    found = stored_findings([account.id])[account.id]
    sports_names = source_findings_and_games(account.id, rows, found, tz, now, h24=h24)
    status = dict(db.session.query(EpgSource.id, EpgSource.last_status)
                  .filter(EpgSource.id.in_([r['id'] for r in rows]))) if rows else {}
    names = {r['id']: r['name'] for r in rows}
    sources = []
    for r in rows:
        refused = None
        if status.get(r['id']) == EPG_STATUS_REFUSED:
            counts = refused_counts(r['last_error'])
            refused = {'got': counts[0] if counts else None,
                       'had': counts[1] if counts else None}
        sources.append({
            'id': r['id'], 'name': r['name'], 'active_here': r['active_here'],
            'extends_here': r['extends_here'], 'status_badge': r['status_badge'],
            'status_label': r['status_label'], 'last_error': r['last_error'],
            'ran_out_note': r['ran_out_note'], 'refreshing': r['refreshing'],
            'enabled': r['enabled'], 'owner_id': r['owner_id'],
            'owner_provider_id': r['owner_provider_id'], 'refused': refused,
            'findings': [{'line': f['line'], 'tip': f['tip']} for f in r['findings']],
        })
    findings = []
    for f, at in found:
        line, tip = finding_text(f, names)
        findings.append({'source_id': f.source_id, 'kind': f.kind, 'subject': f.subject,
                         'count': f.count, 'detail': f.detail, 'found_at': iso_or_none(at),
                         'line': line, 'tip': tip})
    order = account_order_view(account)
    return {'account_id': account.id, 'sources': sources, 'findings': findings,
            'order': ({'follows': order['follows'], 'provider_name': order['provider_name']}
                      if order else None),
            'sports_names': sports_names}


@epg_manager_bp.route('/api/epg-manager/accounts/<int:account_id>')
def account_api(account_id):
    """One account's scope: its scorecard with every channel two or more sources cover, and
    _account_part(). Reads only. The review page's name-match counts are left out (2.9 s on
    prod's account 5): a finding carries the count the page acts on."""
    from ..epg_scorecard import account_scorecard, scorecard_json, sports_json
    account = db.session.get(Account, account_id)
    if account is None:
        return jsonify({'error': 'Account not found.'}), 404
    tz, now = get_display_tz(), datetime.utcnow()
    card = account_scorecard(account_id, tz, _case_sensitive(), with_channels=True,
                             day_of=lambda h: date_label(last_local_day(h, tz), now, tz))
    from .accounts import _epg_source_schedule
    return jsonify({'success': True,
                    **_account_part(account, tz, now, _epg_source_schedule(), is_24h()),
                    'scorecard': scorecard_json(card), 'sports': sports_json(account_id, now)})


@epg_manager_bp.route('/api/epg-manager/providers/<int:provider_id>')
def provider_api(provider_id):
    """A provider's scope: one scorecard over its accounts, streams counted once
    (epg_scorecard.provider_scorecard()), and each account's _account_part() for the To do
    list and the order each account keeps. Reads only."""
    from ..epg_scorecard import provider_scorecard, provider_scorecard_json
    provider = db.session.get(Provider, provider_id)
    if provider is None:
        return jsonify({'error': 'Provider not found.'}), 404
    tz, now = get_display_tz(), datetime.utcnow()
    card = provider_scorecard(provider_id, tz, _case_sensitive())
    from .accounts import _epg_source_schedule
    accounts = {a.id: a for a in Account.query.filter(Account.id.in_(card.accounts))}
    schedule, h24 = _epg_source_schedule(), is_24h()
    return jsonify({'success': True, 'scorecard': provider_scorecard_json(card),
                    'accounts': {str(aid): _account_part(accounts[aid], tz, now, schedule, h24)
                                 for aid in card.accounts}})


@epg_manager_bp.route('/api/epg-manager/channels/<int:channel_id>/listings')
def channel_listings_api(channel_id):
    """Each source's listings for one channel over the next PEEK_HOURS hours, from both
    tables, so the Channels tab can put them side by side. Two queries."""
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found.'}), 404
    # The guide is the provider channel's: its sources are its carriers' merged order.
    unit = unit_of(channel)
    order = unit_order(unit, subscriptions_for(unit.account_ids)) if unit is not None else []
    now = datetime.utcnow()
    end = now + timedelta(hours=PEEK_HOURS)
    out: dict[str, list] = {str(sid): [] for sid in order}
    if order:
        for model in (EPGEntry, EpgAlternateEntry):
            rows = (db.session.query(model.source_id, model.start_time, model.stop_time,
                                     model.title, model.sub_title, model.description)
                    .filter(model.provider_channel_id == unit.id, of_sources(model, order),
                            model.stop_time > now, model.start_time < end))
            for sid, start, stop, title, sub, desc in rows:
                out[str(sid)].append([iso_or_none(start), iso_or_none(stop), title, sub or '',
                                      bool(desc), model is EPGEntry])
    for listings in out.values():
        listings.sort(key=lambda x: x[0])
    return jsonify({'success': True, 'channel_id': channel_id, 'hours': PEEK_HOURS,
                    'current': unit.epg_source_id if unit is not None else None,
                    'listings': out})


@epg_manager_bp.route('/api/epg-manager/accounts/<int:account_id>/shared')
def shared_channels_api(account_id):
    """?xml_id= - the channels on this account an id many channels share misleads, as each
    source the account reads finds them (find_shared_ids()), with the guide each one gets
    now: what Stop using the id lists before it is confirmed. Reads only."""
    account = db.session.get(Account, account_id)
    if account is None:
        return jsonify({'error': 'Account not found.'}), 404
    xml_id = (request.args.get('xml_id') or '').strip()
    if not xml_id:
        return jsonify({'error': 'xml_id is required.'}), 400
    cs = _case_sensitive()
    order = subscriptions_for([account_id])[account_id]
    names = dict(db.session.query(EpgSource.id, EpgSource.name)
                 .filter(EpgSource.id.in_(order))) if order else {}
    parts, channels = [], {}
    for f in shared_ids(order, [account_id], cs):
        if f.account_id != account_id or norm_key(f.entry.xml_id, cs) != norm_key(xml_id, cs):
            continue
        parts.append({'source_id': f.source_id, 'xml_id': f.entry.xml_id,
                      'guide_name': (f.entry.display_names or [f.entry.xml_id])[0],
                      'channel_ids': [ch.id for ch in f.wrong]})
        for ch in f.wrong:
            channels[ch.id] = {'id': ch.id, 'name': ch.name,
                               'guide_from': names.get(ch.epg_source_id)}
    return jsonify({'success': True, 'parts': parts,
                    'channels': sorted(channels.values(),
                                       key=lambda c: ((c['name'] or '').lower(), c['id']))})


# ── Pins: the user's per-channel source, in bulk ─────────────────────────────

#: Why a channel the page sent was left alone, one word each, every branch naming its own.
SKIP_UNCHANGED = 'unchanged'            # already pinned that way (or already unpinned)
SKIP_OTHER_ACCOUNT = 'other_account'    # not a channel of this account
SKIP_NOT_FOUND = 'not_found'            # no channel has the id any more
SKIP_NOT_COUNTED = 'not_counted'        # Use <source>: the finding no longer counts it
SKIP_WORDS = {
    SKIP_UNCHANGED: 'already that way',
    SKIP_OTHER_ACCOUNT: 'not on this account',
    SKIP_NOT_FOUND: 'no longer exist',
    SKIP_NOT_COUNTED: 'no longer counted by the finding',
}


def _pin(account_id: int, channel_ids, source) -> tuple[list[int], list[dict]]:
    """(changed ids, [{'id', 'reason'}] left alone): set_source_override() for each channel
    of this account, a chunk per commit, each chunk its own retry_on_locked unit. `source`
    None clears."""
    cs = _case_sensitive()
    ids = list(dict.fromkeys(channel_ids))
    changed: list[int] = []
    skipped: list[dict] = []
    for start in range(0, len(ids), PIN_CHUNK):
        chunk = ids[start:start + PIN_CHUNK]

        @retry_on_locked()
        def _pin_chunk_and_commit(chunk=chunk):
            done, left = [], []
            src = db.session.get(EpgSource, source.id) if source is not None else None
            seen = set()
            for ch in Channel.query.filter(Channel.id.in_(chunk)):
                seen.add(ch.id)
                if ch.account_id != account_id:
                    left.append({'id': ch.id, 'reason': SKIP_OTHER_ACCOUNT})
                elif set_source_override(ch, src, case_sensitive=cs) is None:
                    left.append({'id': ch.id, 'reason': SKIP_UNCHANGED})
                else:
                    done.append(ch.id)
            left += [{'id': cid, 'reason': SKIP_NOT_FOUND} for cid in chunk if cid not in seen]
            db.session.commit()
            return done, left

        done, left = _pin_chunk_and_commit()
        changed += done
        skipped += left
    return changed, skipped


def _pin_request(account_id):
    """(account, source or None, channel ids, error response) for the two pin routes."""
    account = db.session.get(Account, account_id)
    if account is None:
        return None, None, None, (jsonify({'error': 'Account not found.'}), 404)
    data = request.get_json(silent=True) or {}
    raw = data.get('source_id')
    if raw is not None and not is_whole(raw):
        return None, None, None, (jsonify({'error': 'source_id must be a source id or null'}),
                                  400)
    source = None
    if raw is not None:
        if raw not in subscriptions_for([account_id])[account_id]:
            return None, None, None, (jsonify({'error': "That EPG source isn't one this "
                                                        "account reads."}), 400)
        source = db.session.get(EpgSource, raw)
    # An import resolving these channels at the same time would race the moves.
    busy = refreshing_source_names([account_id])
    if busy:
        return None, None, None, (jsonify({'error': refresh_busy_message(busy)}), 409)
    return account, source, data, None


@epg_manager_bp.route('/api/epg-manager/accounts/<int:account_id>/pins', methods=['POST'])
def pin_channels_api(account_id):
    """Body {channel_ids, source_id}: pin these channels' guide to a source the account
    reads, or clear their pins with source_id null - the channel page's Guide source, for
    many channels at once, through its one writer. Only the ids the page showed are touched."""
    account, source, data, err = _pin_request(account_id)
    if err:
        return err
    try:
        ids = [whole_number(c) for c in data.get('channel_ids') or []]
    except (TypeError, ValueError):
        return jsonify({'error': 'channel_ids must be channel ids.'}), 400
    if not ids:
        return jsonify({'error': 'Nothing selected.'}), 400
    if len(ids) > PIN_MAX:
        return jsonify({'error': f'At most {PIN_MAX:,} channels at a time.'}), 400
    changed, skipped = _pin(account_id, ids, source)
    return _pinned_answer(account, source, changed, skipped)


@epg_manager_bp.route('/api/epg-manager/accounts/<int:account_id>/use-better', methods=['POST'])
def use_better_source_api(account_id):
    """Body {source_id, channel_ids}: the better-source finding's Use <source>. Only the
    channels the page listed are touched, and each is pinned only if the finding still
    counts it for that source now (epg_scorecard.better_channels()); the rest are counted as
    skipped (DESIGN-epg-sources.md §16: a bulk action carries the ids the user was shown and
    never recomputes "everything that matches" at write time)."""
    from ..epg_scorecard import account_scorecard, better_channels
    account, source, data, err = _pin_request(account_id)
    if err:
        return err
    if source is None:
        return jsonify({'error': 'source_id is required.'}), 400
    try:
        shown = list(dict.fromkeys(whole_number(c) for c in data.get('channel_ids') or []))
    except (TypeError, ValueError):
        return jsonify({'error': 'channel_ids must be channel ids.'}), 400
    if not shown:
        return jsonify({'error': 'Nothing selected.'}), 400
    if len(shown) > PIN_MAX:
        return jsonify({'error': f'At most {PIN_MAX:,} channels at a time.'}), 400
    # The local day, as the page's list and the stored finding judge reach: a UTC day here
    # would skip channels the person was just shown (dev/changelog/1913).
    tz = get_display_tz()
    card = account_scorecard(account_id, tz, _case_sensitive(), with_channels=True,
                             day_of=lambda h: last_local_day(h, tz).isoformat())
    still = {c.channel_id for c in better_channels(card) if c.best == source.id}
    ids = [cid for cid in shown if cid in still]
    changed, skipped = _pin(account_id, ids, source) if ids else ([], [])
    skipped += [{'id': cid, 'reason': SKIP_NOT_COUNTED} for cid in shown if cid not in still]
    return _pinned_answer(account, source, changed, skipped)


def _pinned_answer(account, source, changed: list, skipped: list):
    """The answer DESIGN-epg-sources.md §16 asks of a bulk action: how many were applied,
    and which were left alone and why, each id with its reason and the reasons counted in
    the message."""
    from collections import Counter
    from ..epg_scorecard import recheck_soon
    if changed:
        recheck_soon(f'EPG source pins changed on account #{account.id}')
    n = len(changed)
    if source is None:
        text = (f'Cleared {counted(n, "pin")}. Those channels take their guide from the first '
                'source in the order again.')
    else:
        text = (f'Pinned {counted(n, "channel")} to "{source.name}": '
                f'{plural(n, "its", "their")} guide starts with it whatever the order says.')
    if skipped:
        why = Counter(s['reason'] for s in skipped)
        parts = [f'{k:,} {SKIP_WORDS[reason]}' for reason, k in why.most_common()]
        text += (f' {counted(len(skipped), "channel")} {plural(len(skipped), "was", "were")} '
                 f'left alone: {", ".join(parts)}.')
    return jsonify({'success': True, 'changed': n, 'changed_ids': changed,
                    'skipped': len(skipped), 'skipped_ids': skipped, 'message': text})


# ── Similar schedules: the scan ──────────────────────────────────────────────

def _scan_dict(scan):
    if scan is None:
        return None
    return {
        'id': scan.id, 'status': scan.status,
        'started_at': format_local(scan.started_at, 'short_datetime', none_value=None),
        'finished_at': format_local(scan.finished_at, 'short_datetime', none_value=None),
        'listings_as_of': format_local(scan.listings_as_of, 'short_datetime', none_value=None),
        'elapsed_ms': scan.elapsed_ms, 'listings': scan.listings, 'schedules': scan.schedules,
        'clusters': scan.clusters, 'identical': scan.identical, 'links': scan.links,
        'error': scan.error,
    }


@epg_manager_bp.route('/api/epg-manager/scan')
def scan_status_api():
    """The latest scan of any status, for the page's and the Maintenance card's poll."""
    return jsonify({'success': True, 'scan': _scan_dict(latest_scan())})


@epg_manager_bp.route('/api/epg-manager/scan', methods=['POST'])
def start_scan_api():
    """Start a similarity scan. 409 with the blocker named when admission refuses it, or
    when one is already running - a refusal is never silent."""
    running = EpgScan.query.filter_by(status=EPG_SCAN_RUNNING).first()
    if running is not None:
        return jsonify({'error': 'A scan is already running.'}), 409
    scan, reason = start_scan(current_app._get_current_object())
    if scan is None:
        return jsonify({'error': f'{reason[0].upper()}{reason[1:]}, so the scan did not start. '
                                 'Try again when it has finished.'}), 409
    return jsonify({'success': True, 'scan': _scan_dict(scan)}), 202


def _cluster_query(scan_id, kind, source_id, q, group_id):
    """The cluster ids to list, with their schedule counts, as a subquery: clusters of
    two or more, or any cluster with a link, narrowed by the filters. Every filter is a
    property some schedule in the cluster has."""
    S = EpgScanSchedule
    base = db.session.query(S.cluster.label('cluster'), func.count(S.id).label('n'),
                            func.count(func.distinct(S.h_exact)).label('variants'),
                            func.max(S.channel_count).label('top')).filter(S.scan_id == scan_id)
    # Two IN lists rather than a join on `a_id = id OR b_id = id`: SQLite cannot drive the
    # OR off an index, and the join form took 28 s over prod's 10,763 links where this
    # takes 20 ms (dev/changelog/1325).
    linked = db.session.query(S.cluster).filter(
        S.scan_id == scan_id,
        or_(S.id.in_(db.session.query(EpgScanLink.a_id).filter(EpgScanLink.scan_id == scan_id)),
            S.id.in_(db.session.query(EpgScanLink.b_id).filter(EpgScanLink.scan_id == scan_id))))
    if source_id is not None:
        base = base.filter(S.cluster.in_(
            db.session.query(S.cluster).filter(S.scan_id == scan_id, S.source_id == source_id)))
    if group_id is not None:
        member_ids = db.session.query(ChannelGroupMember.channel_id).filter(
            ChannelGroupMember.group_id == group_id)
        base = base.filter(S.cluster.in_(
            db.session.query(S.cluster).join(
                EpgScanScheduleChannel, EpgScanScheduleChannel.schedule_id == S.id)
            .filter(S.scan_id == scan_id, EpgScanScheduleChannel.channel_id.in_(member_ids))))
    if q:
        like = f'%{q}%'
        by_name = (db.session.query(EpgScanScheduleChannel.schedule_id)
                   .join(Channel, Channel.id == EpgScanScheduleChannel.channel_id)
                   .filter(EpgScanScheduleChannel.scan_id == scan_id, Channel.name.ilike(like)))
        base = base.filter(S.cluster.in_(
            db.session.query(S.cluster).filter(
                S.scan_id == scan_id, or_(S.epg_id.ilike(like), S.id.in_(by_name)))))
    grouped = base.group_by(S.cluster)
    if kind == KIND_IDENTICAL:
        grouped = grouped.having(func.count(S.id) > 1).having(func.count(func.distinct(S.h_exact)) == 1)
    elif kind == KIND_DETAILS:
        grouped = grouped.having(func.count(S.id) > 1).having(func.count(func.distinct(S.h_exact)) > 1)
    elif kind == KIND_RELATED:
        grouped = grouped.having(S.cluster.in_(linked))
    else:
        grouped = grouped.having(or_(func.count(S.id) > 1, S.cluster.in_(linked)))
    return grouped


def _schedule_view(s, source_names, channels, tz, h24):
    names = [c for c in channels.get(s.id, [])]
    return {
        'id': s.id, 'source_id': s.source_id,
        'source_name': source_names.get(s.source_id, 'No source') if s.source_id else 'No source',
        'epg_id': s.epg_id, 'spellings': [x for x in json.loads(s.spellings or '[]') if x != s.epg_id],
        'active': s.active, 'channel_count': s.channel_count,
        'channels': names[:NAMES_SHOWN], 'more_channels': max(s.channel_count - NAMES_SHOWN, 0),
        'listings': s.listings,
        'until': format_local(s.until, 'monthday_time', tz=tz, h24=h24) if s.until else None,
        'described': s.described, 'desc_chars': s.desc_chars, 'subtitled': s.subtitled,
        'marked': s.marked,
    }


def _lead_key(s):
    """The copy a cluster is shown against: the guide for a channel first, then the
    one with the most description text, listings and channels."""
    return (not s.active, -s.desc_chars, -s.listings, -s.channel_count, s.epg_id.lower())


def similar_view(result, kind, source_id, group_id, q, page) -> dict:
    """One page of the scan's clusters, narrowed by the filters, with each copy compared to
    its cluster's lead and the cluster's links to other clusters. A fixed number of queries
    whatever the guide's size: the clusters to show are chosen in SQL, and only that page's
    schedules, channels and links are loaded."""
    tz, h24 = get_display_tz(), is_24h()
    source_names = dict(db.session.query(EpgSource.id, EpgSource.name))
    sub = _cluster_query(result.id, kind, source_id, q, group_id).subquery()
    total = db.session.query(func.count()).select_from(sub).scalar() or 0
    pages = max((total + PER_PAGE - 1) // PER_PAGE, 1)
    page = min(page, pages)
    chosen = (db.session.query(sub.c.cluster)
              .order_by(sub.c.n.desc(), sub.c.top.desc(), sub.c.cluster)
              .offset((page - 1) * PER_PAGE).limit(PER_PAGE).all())
    cluster_ids = [c for (c,) in chosen]
    # Each kind's count, the same query under its own kind - four fixed queries.
    counts = {}
    for k in KINDS + ('',):
        counts[k or 'all'] = (total if k == kind else db.session.query(func.count()).select_from(
            _cluster_query(result.id, k, source_id, q, group_id).subquery()).scalar() or 0)

    S = EpgScanSchedule
    rows = (S.query.filter(S.scan_id == result.id, S.cluster.in_(cluster_ids)).all()
            if cluster_ids else [])
    ids = [s.id for s in rows]
    link_rows = (EpgScanLink.query.filter(
        EpgScanLink.scan_id == result.id,
        or_(EpgScanLink.a_id.in_(ids), EpgScanLink.b_id.in_(ids))).all() if ids else [])
    other_ids = {x.a_id for x in link_rows} | {x.b_id for x in link_rows}
    other_ids -= set(ids)
    others = S.query.filter(S.id.in_(list(other_ids))).all() if other_ids else []
    by_id = {s.id: s for s in rows + others}
    channels: dict = {}
    if by_id:
        for sched_id, name in (db.session.query(EpgScanScheduleChannel.schedule_id, Channel.name)
                               .join(Channel, Channel.id == EpgScanScheduleChannel.channel_id)
                               .filter(EpgScanScheduleChannel.schedule_id.in_(list(by_id)))
                               .order_by(Channel.name)):
            channels.setdefault(sched_id, []).append(name)
    views = {sid: _schedule_view(s, source_names, channels, tz, h24) for sid, s in by_id.items()}

    links_of: dict = {}
    for x in link_rows:
        for me, other, only_me, only_other in ((x.a_id, x.b_id, x.only_a, x.only_b),
                                               (x.b_id, x.a_id, x.only_b, x.only_a)):
            if me in by_id and by_id[me].cluster in cluster_ids:
                links_of.setdefault(by_id[me].cluster, []).append({
                    'from': views[me], 'to': views[other], 'verdict': x.verdict,
                    'summary': _link_summary(x, only_me, only_other)})

    by_cluster: dict = {}
    for s in rows:
        by_cluster.setdefault(s.cluster, []).append(s)
    clusters = []
    for cid in cluster_ids:
        members = sorted(by_cluster.get(cid, []), key=_lead_key)
        if not members:
            continue
        lead = members[0]
        copies = []
        for s in members:
            v = dict(views[s.id])
            v['is_lead'] = s.id == lead.id
            v['same_as_lead'] = s.h_exact == lead.h_exact
            v['differs_in'] = [label for col, label in FACETS
                               if getattr(s, col) != getattr(lead, col)]
            copies.append(v)
        identical = all(s.h_exact == lead.h_exact for s in members)
        clusters.append({
            'id': cid, 'n': len(members), 'identical': identical,
            'kind_label': ('Identical in every way' if identical and len(members) > 1
                           else 'Same programs, details differ' if len(members) > 1
                           else 'One copy'),
            'copies': copies,
            'links': sorted(links_of.get(cid, []),
                            key=lambda x: (list(VERDICTS).index(x['verdict']), x['to']['epg_id'].lower())),
        })
    return {'clusters': clusters, 'counts': counts, 'total': total, 'page': page,
            'pages': pages, 'per_page': PER_PAGE}


@epg_manager_bp.route('/api/epg-manager/similar')
def similar_api():
    """The scan's state and one page of its clusters: ?source= (clusters with a copy in that
    source), ?group_id=, ?q= (an id or channel name), ?kind=, ?page=. Reads only."""
    scan, result = latest_scan(), latest_result()
    kind = request.args.get('kind') or ''
    if kind not in KINDS:
        kind = ''
    group_id = request.args.get('group_id', type=whole_number)
    if group_id and db.session.get(ChannelGroup, group_id) is None:
        return jsonify({'error': 'Merged channel not found.'}), 404
    body = {'success': True, 'scan': _scan_dict(scan), 'result': _scan_dict(result)}
    if result is None:
        return jsonify({**body, 'clusters': [], 'counts': {}, 'total': 0, 'page': 1,
                        'pages': 1, 'per_page': PER_PAGE})
    view = similar_view(result, kind, request.args.get('source', type=whole_number), group_id,
                        (request.args.get('q') or '').strip()[:100],
                        max(request.args.get('page', 1, type=whole_number) or 1, 1))
    return jsonify({**body, **view})


def _link_summary(x, only_me, only_other):
    """The compare-sources page's sentence for a verdict (routes/channels.py), in the
    scan's two-sided wording."""
    if x.verdict == CMP_IDENTICAL:
        return f'All {counted(x.compared, "program")} match where both list.'
    if x.verdict == CMP_DESCRIPTIONS:
        return (f'All {counted(x.compared, "program")} match, but only one side describes '
                f'{counted(x.description_gaps, "of them", "of them")}.')
    parts = []
    if x.moved:
        parts.append(f'{counted(x.moved, "program")} moved'
                     + (f' (up to {x.largest_move_min} min)' if x.largest_move_min else ''))
    if x.different:
        parts.append(f'{x.different} different')
    if only_me:
        parts.append(f'{only_me} only here')
    if only_other:
        parts.append(f'{only_other} only there')
    return (f'{x.same + x.moved:,} of {counted(x.compared, "program")} match'
            + (': ' + ', '.join(parts) if parts else '') + '.')
