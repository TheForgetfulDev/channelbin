"""What the Channel collections list and a collection's page show (DESIGN-collections.md 5,
D10, D11, D17, D18, dev/changelog/2260; drawn as mockup 111).

Everything here reads. A collection's rows, search, history and check are
app/channel_collections.py's, and a member's measurements, the history's lines and the Health
check card are built by app/output_arrangement_view.py's helpers, which the page of a category
built on the collection reads too, so the two pages cannot say different things about one channel.

Must be called inside a request: the addresses are url_for()'s."""

import os

from flask import url_for

from . import channel_collections, db, test_sources
from .channel_collections import of_collection
from .database import (DYNAMIC_IN, DYNAMIC_NO_MATCH, DYNAMIC_UNDER_BAR, DYNAMIC_WAITING,
                       OD_JOB_STATUS_SCHEDULED, TEST_STATUS_COMPLETED, Account, Channel, ChannelCollection, ChannelGroup, OnDemandTestJob, OutputDynamicMember,
                       ProviderChannel)
from .fmt_utils import counted, join_labels
from .tz_utils import format_local, get_display_tz, is_24h

#: A member's standing on its collection's page, with its badge and the words under it. Every
#: branch that reads one names all three.
STATUS_IN = 'in'
STATUS_LEFT_OUT = 'leftout'
STATUS_NO_MATCH = 'nomatch'
STATUS_WORDS = {
    STATUS_IN: ('b-done', 'In it', 'It is in the channel collection.'),
    STATUS_LEFT_OUT: ('b-neutral', 'Left out', 'Left out by you. It stays out until you put it back.'),
    STATUS_NO_MATCH: ('b-neutral', 'No longer matches', 'The search no longer finds it.'),
}

#: The /api/user-prefs key of the Channels table's columns, one layout for every collection.
COLUMNS_PREF = 'collection_columns'


def _status(member, on_output: bool = True) -> tuple:
    """(STATUS_*, the reason in words) of one member. One the owner left out is Left out
    whatever its state, and every state is named. One the IPTV output's bar holds back (under
    it, or waiting for a check) is in the collection all the same: whether IPTV players get
    it is the category's to say (DESIGN-collections.md D20), and its row says so in its tip."""
    if member.left_out_at is not None:
        return STATUS_LEFT_OUT, STATUS_WORDS[STATUS_LEFT_OUT][2]
    if member.state == DYNAMIC_NO_MATCH:
        return STATUS_NO_MATCH, f'{member.reason or "The search no longer finds it"}. It keeps its place here.'
    if member.state == DYNAMIC_IN:
        return STATUS_IN, ('You added it by hand, so it stays whatever the search finds.' if member.added_at is not None
                           else STATUS_WORDS[STATUS_IN][2])
    if member.state in (DYNAMIC_UNDER_BAR, DYNAMIC_WAITING):
        if not on_output:
            # A verdict of a bar that went with its category: the refresh that clears it is
            # waiting its turn (output_arrangement.delete_category()). It is simply in.
            return STATUS_IN, STATUS_WORDS[STATUS_IN][2]
        why = member.reason or ('Under the bar' if member.state == DYNAMIC_UNDER_BAR else 'Not checked yet')
        return STATUS_IN, (f'It is in the channel collection. IPTV players are not sent it from its '
                           f'category right now: {why[:1].lower()}{why[1:]}.')
    raise ValueError(f'unknown dynamic member state {member.state!r}')


def _schedule_words(job, ct_cfg: dict, tz, h24) -> dict:
    """A check's schedule for a list row: a short state, the words for it and its tip."""
    from .routes.channel_groups import _schedule_ctx
    if job is None:
        return {'k': 'none', 'word': 'No health check', 'tip': 'This channel collection has no health check, which should not happen.'}
    sched = _schedule_ctx(job, ct_cfg)
    last = format_local(job.completed_at, 'short_datetime', none_value='', tz=tz, h24=h24)
    ran = f'Last run {last}.' if last else 'It has not run yet.'
    if job.last_run_note:
        ran = f'{ran} {job.last_run_note}'
    if sched['mode'] == 'manual':
        return {'k': 'manual', 'word': 'No schedule', 'tip': f'It runs when you press Test. {ran}'}
    if job.recurring and job.recur_paused:
        return {'k': 'paused', 'word': 'Health check paused', 'tip': f'{sched["label"]}. {ran}'}
    nxt = format_local(job.scheduled_start_time, 'short_datetime', none_value='', tz=tz, h24=h24)
    return {'k': 'sched', 'word': f'Next {nxt}' if nxt else 'Scheduled', 'tip': f'{sched["label"]}. {ran}'}


def _own_words(found: dict) -> dict:
    """{collection id: the categories of the owner's own it is in, drawn} from
    output_listings.own_categories_by_collection(): each with its page, and their names in one
    phrase for the sentences that ask before a change."""
    return {coll_id: {'cats': [{'name': name, 'hidden': hidden,
                                'url': url_for('iptv_output.arrange_category_page', category_id=cat_id)}
                               for cat_id, name, hidden in cats],
                      'names': join_labels(name for _id, name, _hidden in cats)}
            for coll_id, cats in found.items()}


def list_context(cfg: dict) -> dict:
    """The Channel collections list: every collection with how many channels it holds, how it
    is filled, how those channels did in their latest check and when its own check runs next.
    Five queries, and two more per 900 channels held for their latest checks."""
    from .test_lookup import latest_finished_tests_by_channel
    tz, h24 = get_display_tz(), is_24h()
    ct_cfg = cfg.get('channel_testing', {})
    colls = ChannelCollection.query.order_by(db.func.lower(ChannelCollection.name), ChannelCollection.id).all()
    ids = [c.id for c in colls]
    # One job per collection (uq_on_demand_test_jobs_collection), so the map's key is unique.
    jobs = {j.collection_id: j for j in OnDemandTestJob.query.filter(OnDemandTestJob.collection_id.isnot(None))}
    held = {cid: [] for cid in ids}
    groups = dict.fromkeys(ids, 0)
    for cid, lead, group_id in (db.session.query(OutputDynamicMember.collection_id, ProviderChannel.lead_channel_id,
                                                 OutputDynamicMember.group_id)
                                .outerjoin(ProviderChannel, ProviderChannel.id == OutputDynamicMember.provider_channel_id)
                                .filter(OutputDynamicMember.collection_id.isnot(None),
                                        channel_collections.held_filter())):
        if cid not in held:
            continue
        if group_id is not None:
            groups[cid] += 1
        elif lead is not None:
            held[cid].append(lead)
    last = latest_finished_tests_by_channel(sorted({i for rows in held.values() for i in rows}))
    # The category each one is on the IPTV output as, when it is on it (one query).
    from .dynamic_categories import categories_by_collection
    on_output = categories_by_collection()
    # And the categories of the owner's own each one is in (one query).
    from .output_listings import own_categories_by_collection
    own = _own_words(own_categories_by_collection())
    rows = []
    for coll in colls:
        mine = held[coll.id]
        tests = [last[i] for i in mine if i in last]
        passed = sum(1 for t in tests if t.status == TEST_STATUS_COMPLETED)
        failed = len(tests) - passed
        n = len(mine) + groups[coll.id]
        rows.append({
            'id': coll.id, 'name': coll.name, 'url': url_for('channel_collections.collection_page', collection_id=coll.id),
            'n': n, 'count': counted(n, 'channel'), 'by_search': bool(coll.search_params),
            'passed': passed, 'failed': failed, 'unchecked': len(mine) - len(tests),
            'delete_at': format_local(coll.delete_at, 'short_datetime', none_value='', tz=tz, h24=h24),
            'job_id': jobs[coll.id].id if coll.id in jobs else None,
            'check': _schedule_words(jobs.get(coll.id), ct_cfg, tz, h24),
            # When a check scheduled once runs: Test asks before it uses that schedule up.
            'once_at': (format_local(job.scheduled_start_time, 'short_datetime', none_value='a time that is not known', tz=tz,
                                     h24=h24)
                        if (job := jobs.get(coll.id)) is not None and not job.recurring
                        and job.status == OD_JOB_STATUS_SCHEDULED else ''),
            'category': ({'id': on_output[coll.id][0], 'name': on_output[coll.id][1],
                          'url': url_for('iptv_output.arrange_category_page', category_id=on_output[coll.id][0])}
                         if coll.id in on_output else None),
            'own': own.get(coll.id),
        })
    return {
        'rows': rows,
        'stats': {'collections': len(rows), 'by_search': sum(1 for r in rows if r['by_search']),
                  'channels': sum(r['n'] for r in rows), 'failed': sum(r['failed'] for r in rows),
                  'failing': sum(1 for r in rows if r['failed']),
                  'on_output': sum(1 for r in rows if r['category'])},
        'name_max': channel_collections.NAME_MAX,
        'search_url': url_for('channels.channel_browser'),
    }


def _shot(ch, last, shots: dict, ctx: dict):
    """The newest screenshot of a channel: a health check's, or one captured by hand since. None
    when there is none. `earlier` says the latest check took none, so the picture is older than
    what the row's other cells say. The file is never looked at here."""
    from .storage_dirs import manual_screenshot_path
    path, at, test_id = shots.get(ch.id, (None, None, None))
    by_hand = ch.screenshot_captured_at is not None and (at is None or ch.screenshot_captured_at >= at)
    if by_hand:
        path, at = manual_screenshot_path(ctx['cfg'], ch.id), ch.screenshot_captured_at
    if path is None:
        return None
    earlier = last is not None and (at < last.test_started_at if by_hand else test_id != last.id)
    url = url_for('channel_tests.serve_screenshot', filename=os.path.basename(path),
                  # A hand capture keeps one file name, so its time is what makes a new one load.
                  **({'v': int(at.timestamp())} if by_hand else {}))
    return {'url': url, 'when': ctx['dyn_when'](at), 'by_hand': by_hand, 'earlier': earlier}


def _member_items(coll, ctx: dict) -> list:
    """Every channel and channel group a collection holds or has held, the ones in it first,
    then by name. One query for the channels, a few per 900 of them for their latest checks
    and screenshots, and a fixed number more when it holds a group."""
    from .channel_collections import serving_channels, unchecked_in_groups
    from .duplicate_streams import row_key
    from .dynamic_categories import Bar, category_of, check_time_words
    from .output_arrangement_view import _account, _measured, checked_on_accounts
    from .stream_outcome import short_reason
    from .test_lookup import latest_finished_tests_by_channel, latest_screenshots_by_channel
    owner = of_collection(coll.id)
    on_output = category_of(coll.id) is not None
    found = (db.session.query(OutputDynamicMember, Channel)
             .join(ProviderChannel, ProviderChannel.id == OutputDynamicMember.provider_channel_id)
             .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
             .filter(owner.owns(OutputDynamicMember)).all())
    group_members = OutputDynamicMember.query.filter(owner.owns(OutputDynamicMember),
                                                     OutputDynamicMember.group_id.isnot(None)).all()
    groups, serving, group_off = {}, {}, set()
    if group_members:
        group_ids = sorted({m.group_id for m in group_members})
        serving = serving_channels(group_ids)
        group_off = unchecked_in_groups(group_ids)
        groups = dict(db.session.query(ChannelGroup.id, ChannelGroup.name).filter(ChannelGroup.id.in_(group_ids)).all())
    ids = [ch.id for _m, ch in found] + [ch.id for ch in serving.values() if ch is not None]
    # No bar: _measured() then names no part of one a channel misses.
    ctx.update(dyn_bar=Bar(), dyn_when=check_time_words(ctx['tz'], ctx['h24']),
               dyn_last=latest_finished_tests_by_channel(ids),
               dyn_passed=latest_finished_tests_by_channel(ids, passed_only=True))
    shots = latest_screenshots_by_channel(ids)
    # A channel whose latest check ran on another account's copy of its stream says which.
    ctx['dyn_checked_on'] = checked_on_accounts(ctx['dyn_last'])
    # And one another check ran names that check; this one's own goes without saying.
    own_job = db.session.query(OnDemandTestJob.id).filter_by(collection_id=coll.id).scalar()
    ran_by = test_sources.foreign(ctx['dyn_last'], lambda t: own_job is not None and t.job_id == own_job)
    accounts = {a.id: a for a in Account.query.all()}
    account_views = {}

    def account_of(ch):
        if ch is None:
            return None
        if ch.account_id not in account_views:
            account_views[ch.account_id] = _account(accounts.get(ch.account_id))
        return account_views[ch.account_id]

    def item(member, name, url, ch, is_group, checks_off=False):
        status, why = _status(member, on_output)
        when = member.left_out_at or member.state_since
        last = ctx['dyn_last'].get(ch.id) if ch is not None else None
        return {
            'member': member.id, 'name': name, 'url': url, 'is_group': is_group,
            'kind_label': 'Merged channel' if is_group else 'Channel',
            'status': status, 'why': why, 'account': account_of(ch),
            # The channel a group is checked through, for the Account cell and Preview.
            'via': ({'name': ch.name, 'url': ctx['channel_url'](ch.id)} if is_group and ch is not None else None),
            'channel': ch.id if ch is not None else None,
            # What a running test names it by, whichever account's copy it opens.
            'stream': row_key(ch) if ch is not None else None,
            **_measured(member, ch, ctx, checks_off=checks_off),
            'ran_by': ran_by.get(ch.id) if ch is not None else None,
            # What was wrong in its latest check: a few words, and the check's own text in full.
            'reason': short_reason(last), 'reason_detail': (last.error_detail or '') if last is not None else '',
            'shot': _shot(ch, last, shots, ctx) if ch is not None else None,
            'check_on': member.check_off_at is None, 'by_hand': member.added_at is not None,
            'since': format_local(when, 'date', none_value='', tz=ctx['tz'], h24=False),
            'since_sort': when.isoformat() if when is not None else None,
            'hay': (name or '').lower(),
        }

    items = [item(member, ch.name, ctx['channel_url'](ch.id), ch, False) for member, ch in found]
    for member in group_members:
        if member.group_id not in groups:
            continue    # deleted under this page: its teardown takes the row
        ch = serving.get(member.group_id)
        items.append(item(member, groups[member.group_id],
                          url_for('channel_groups.group_detail', group_id=member.group_id), ch, True,
                          checks_off=ch is not None and (member.group_id, ch.id) in group_off))
    rank = {STATUS_IN: 0, STATUS_LEFT_OUT: 1, STATUS_NO_MATCH: 2}
    items.sort(key=lambda it: (rank[it['status']], it['hay'], it['member']))
    return items


def _fills(coll, ctx: dict) -> dict:
    """What fills a collection: its search in words and what it finds now, or that it is filled
    by hand; how many members were added and left out by hand; how its last refresh went."""
    from dataclasses import replace
    from urllib.parse import urlencode
    from . import auto_rules
    from .auto_rules_view import _searches
    from .channel_search import SearchContext, SearchStateError, standing_counts
    from .output_arrangement_view import _TRIGGER_WORDS
    base = url_for('channels.channel_browser')
    fill_url = f'{base}?{urlencode([("coll", str(coll.id))])}'
    out = {'by_search': bool(coll.search_params), 'lines': None, 'open_url': '', 'edit_url': fill_url,
           'add_url': fill_url, 'found': None, 'hidden': 0, 'hidden_url': '', 'missing': '', 'shows_members': False,
           'waiting': coll.refresh_waiting or '', 'error': coll.refresh_error or '',
           'refreshed': format_local(coll.refreshed_at, 'datetime', none_value='', tz=ctx['tz'], h24=ctx['h24']),
           'trigger': _TRIGGER_WORDS.get(coll.refresh_trigger, '')}
    if not coll.search_params:
        return out
    out['open_url'] = f'{base}?{coll.search_params}'
    try:
        state = channel_collections.parse_search(coll.search_params)
    except SearchStateError:
        return out
    out['edit_url'] = f'{base}?{urlencode(replace(state, coll=coll.id).to_params(explicit=True))}'
    described = _searches([coll], ctx['tz'], ctx['h24'], with_gone=True).get(coll.id)
    out['lines'] = described['lines'] if described else None
    out['missing'] = auto_rules.missing_names(state, auto_rules.known_names([state]))
    out['shows_members'] = 'showmembers' in state.standing
    wide = channel_collections.with_hidden(state)
    try:
        # Counted the way refresh() fills a collection: any group stands in for its channels.
        sctx = SearchContext.build()
        total = standing_counts(state, sctx)[1]
        everything = standing_counts(wide, sctx)[1]
    except SearchStateError:
        return out
    out['found'] = total
    out['hidden'] = max(0, everything - total)
    out['hidden_url'] = f'{base}?{urlencode(wide.to_params(explicit=True))}'
    return out


def detail_context(collection_id: int, cfg: dict):
    """A collection's page: its head, its Channels table, its History and its Settings cards
    (D17). None when the collection is gone."""
    from .output_arrangement_view import check_view, history_view
    from .output_feed_view import channel_url_maker
    from .tz_utils import local_input_value
    coll = db.session.get(ChannelCollection, collection_id)
    if coll is None:
        return None
    owner = of_collection(coll.id)
    ctx = {'cfg': cfg, 'tz': get_display_tz(), 'h24': is_24h(), 'channel_url': channel_url_maker()}
    items = _member_items(coll, ctx)
    check = check_view(channel_collections.check_job(owner), cfg, ctx)
    held = [it for it in items if it['status'] == STATUS_IN]
    counts = {
        'held': len(held), 'left_out': sum(1 for it in items if it['status'] == STATUS_LEFT_OUT),
        'no_match': sum(1 for it in items if it['status'] == STATUS_NO_MATCH),
        'by_hand': sum(1 for it in held if it['by_hand']),
        'check_off': sum(1 for it in held if not it['check_on']),
        'never': sum(1 for it in held if not it['checked'] and it['check_on'] and not it['checks_off']),
        'failed': sum(1 for it in held if it['checked'] and not it['checked_ok']),
    }
    fills = _fills(coll, ctx)
    if not items:
        lead = 'Nothing is in it yet.'
    elif fills['by_search'] and counts['by_hand']:
        lead = (f"{counted(counts['held'], 'channel')}. A search fills it, and "
                f"{counted(counts['by_hand'], 'channel')} you added by hand "
                f"{'stays' if counts['by_hand'] == 1 else 'stay'} whatever it finds.")
    else:
        lead = f"{counted(counts['held'], 'channel')}. " + (
            'A search fills it: channels join and leave as the search finds them.' if fills['by_search']
            else 'Filled by hand: it holds the channels you added.')
    from .dynamic_categories import category_of
    on = category_of(coll.id)
    used = None
    if on is not None:
        cat, dyn = on
        from .dynamic_categories import bar_of, sent_filter
        from .database import OutputDynamicMember as _Member
        used = {'id': cat.id, 'name': cat.name or '', 'follows': bool(dyn.name_follows), 'hidden': bool(cat.hidden),
                'url': url_for('iptv_output.arrange_category_page', category_id=cat.id),
                'sent': _Member.query.filter(_Member.collection_id == coll.id, sent_filter()).count(),
                'bar': ', '.join(bar_of(dyn).words())}
    from .output_listings import own_categories_by_collection
    own = _own_words(own_categories_by_collection([coll.id])).get(coll.id)
    api = url_for('channel_collections.collection_api', collection_id=coll.id)
    view = {'id': coll.id, 'name': coll.name, 'by_search': fills['by_search'],
            'category': ({'id': used['id'], 'name': used['name']} if used else None),
            'own_names': own['names'] if own else '',
            'delete_at': format_local(coll.delete_at, 'datetime', none_value='', tz=ctx['tz'], h24=ctx['h24']),
            'delete_at_value': local_input_value(coll.delete_at) if coll.delete_at else '',
            'delete_at_utc': f'{coll.delete_at.isoformat()}Z' if coll.delete_at else ''}
    boot = {
        'collection': view, 'items': items, 'counts': counts,
        'status_words': {k: list(v) for k, v in STATUS_WORDS.items()},
        'groups': [{'id': gid, 'name': name} for gid, name in channel_collections.addable_groups(owner)],
        'check': ({k: check[k] for k in ('job_id', 'name', 'state', 'schedule', 'profile_id', 'profiles', 'no_profile',
                                         'check_profiles')} if check else None),
        'columns_pref': COLUMNS_PREF, 'name_max': channel_collections.NAME_MAX,
        'api': api, 'api_root': url_for('channel_collections.collections_list_api'),
        'output_api': url_for('channel_collections.collection_output', collection_id=coll.id),
        'list_url': url_for('channel_collections.collections_page'), 'fill_url': fills['add_url'],
    }
    return {'collection': view, 'lead': lead, 'counts': counts, 'fills': fills, 'check': check, 'used': used,
            'own': own,
            'history': history_view(owner, ctx), 'window_label': check['window_label'] if check else '',
            'has_items': bool(items), 'boot': boot}
