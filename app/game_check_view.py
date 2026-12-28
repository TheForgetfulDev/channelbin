"""A game's health check page (dev/changelog/1888, mockup 77): the channels carrying a game in the
order a recording of it starts on them and moves along them, each with its latest result from any
check (dev/changelog/1887's answer, as a channel group's page shows it), the game's last check of
them and its progress while one runs. The page is the channel group page's Channels card in a mode
of its own (templates/sports_game_check.html, static/js/group-detail.js's `isGame`); this module
builds its rows and its head.

A row's test is "this check's" when the game's check took it (ChannelTest.game_check_event_id);
any other names its source. The bar is the game's last pass, read from what game_check keeps on
the event as each turn ends. Must be called inside an app context."""
from datetime import datetime

from . import db
from . import game_check as gc


def _star(event_id: int, cfg: dict) -> tuple:
    """({channel id: 'record' | 'play' | 'both'}, why the play differs): the channel a recording of
    the game would start on if it started now and the one its sports channel would play, from
    sports_view.channel_now(), the answer Channel it would use gives (one search, whatever the
    count), and, when the two are apart, the sentence that says why, for the play's row
    (dev/changelog/2186)."""
    from .sports_view import channel_now
    payload, status = channel_now(event_id, cfg)
    if status != 200:
        return {}, ''
    out = {}
    for side, key in (('record', 'record'), ('play', 'play')):
        ch = (payload.get(side) or {}).get('channel')
        if ch:
            out[ch['id']] = 'both' if ch['id'] in out else key
    return out, (payload.get('play') or {}).get('differs') or ''


def rows(event, cfg: dict, now: datetime) -> dict:
    """{'rows', 'total', 'at_start'} for the game's check page and its live refresh: one row per
    channel in the order a recording takes them (game_check.event_walk(): as of the game's start
    once no listing of it is on now, `at_start`, so a check of such a game shows what it checked),
    the group page's row shape (channel_tests._channel_result_row()) plus `order`, `best`
    (_star()) and `group` (the channel group whose showing brought it in, else the first it is
    in). `total` counts provider streams, the rows the page draws once each account's copies of
    one stream are folded behind one (`stream`, dev/changelog/2189). A fixed handful of queries
    and two searches at most, whatever the count."""
    from .channel_tester import resolve_health_check_settings
    from .channel_groups import memberships_of_channels_q
    from .database import Account, Channel, ChannelGroup, ChannelGroupMember
    from .game_check import event_walk
    from . import test_sources
    from .routes.channel_tests import _channel_result_row
    from .stream_tests import coverage
    from .test_lookup import latest_finished_tests_by_channel
    walk = event_walk(event, cfg, now)
    found = walk.found
    channels = list(found.channels)
    ids = [c.id for c in channels]
    # Loaded up front and set on each channel, so a row's account is never a query of its own.
    if ids:
        from sqlalchemy.orm.attributes import set_committed_value
        accounts = {a.id: a for a in Account.query.filter(
            Account.id.in_({c.account_id for c in channels if c.account_id is not None}))}
        for ch in channels:
            set_committed_value(ch, 'account', accounts.get(ch.account_id))
    groups = {}
    if ids:
        for cid, gid, name in (memberships_of_channels_q(ChannelGroup.id, ChannelGroup.name)
                               .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
                               .filter(Channel.id.in_(ids))
                               .order_by(ChannelGroupMember.group_id)):
            groups.setdefault(cid, {'id': gid, 'name': name, 'url': f'/channel-groups/{gid}'})
    latest = latest_finished_tests_by_channel(ids)
    sources = test_sources.foreign(latest, lambda t: t.game_check_event_id == event.id)
    covered = coverage(channels, latest)
    duration = resolve_health_check_settings(cfg.get('channel_testing', {}), None)['test_duration_seconds']
    star, differs = _star(event.id, cfg) if ids else ({}, '')
    out = [_channel_result_row(ch, latest.get(ch.id), duration, covered,
                               order=n, best=star.get(ch.id), group=groups.get(ch.id),
                               test_source=sources.get(ch.id), recording_enabled=False, test_enabled=False,
                               disabled=False, in_guide=False, monitored=True, tags=[],
                               epg_channel_id=ch.epg_channel_id or '', lifecycle=None, lifecycle_date='',
                               format_source=None, format_blocked=False, mismatch=False, is_best=False)
           for n, ch in enumerate(channels, start=1)]
    from .duplicate_streams import row_key
    for ch, row in zip(channels, out):
        # Why it is on the list and in its place (dev/changelog/2187).
        row['why'] = found.why.get(ch.id, '')
        if row.get('best') == 'play' and differs:
            row['best_note'] = differs
        # One row per stream, each account's copy behind it, as a group's page (dev/changelog/2189).
        row['stream'] = row_key(ch)
    others = other_copies(event.id, channels, cfg)
    # Where a recording or the play would start is sometimes a better carrier of a listed stream
    # than the row the walk lists (recording_copies.start_target()): the star goes on the stream's
    # row and names the copy.
    listed = {row['channel_id'] for row in out}
    by_stream = {str(row['stream']): row for row in out}
    for cid, best in star.items():
        if cid in listed:
            continue
        for key, copies in others.items():
            if any(c['channel_id'] == cid for c in copies):
                row = by_stream.get(key)
                if row is not None:
                    row['best'] = 'both' if row.get('best') and row['best'] != best else (row.get('best') or best)
                    row['best_copy'] = cid
                break
    return {'rows': out, 'total': len({row['stream'] for row in out}), 'at_start': walk.at_start,
            'others': others}


# duplicated from app/routes/channel_groups.py::_auto_backups() - the copy's shape, so the group
# page's script draws both; a game's copies are a recording's, not a group's stream_candidates().
def other_copies(event_id, channels, cfg: dict) -> dict:
    """{str(stream key): [copy, ...]} for the game check page's opened rows: each listed
    channel's rows on other accounts that a recording could move to
    (duplicate_streams.playable_rows_by_stream(), narrowed by narrow_copies() as every picker
    narrows them), the shape routes.channel_groups._auto_backups() gives a group's page. A row a
    one-copy answer keeps off this game is listed with `off`, since it is still a last resort
    (recording_copies.kept_off_for()). A fixed handful of queries whatever the count
    (dev/changelog/2189)."""
    from .account_blocks import blocked_account_ids
    from .channel_avoids import kept_off_rows
    from .database import Account
    from .duplicate_streams import narrow_copies, playable_rows_by_stream, row_key
    if not channels:
        return {}
    listed = {ch.id for ch in channels}
    by_stream = playable_rows_by_stream(channels, cfg)
    candidates = [c for rows_ in by_stream.values() for c in rows_ if c.id not in listed]
    if not candidates:
        return {}
    usable = narrow_copies(candidates, blocked_account_ids(None))
    kept_off = kept_off_rows(event_id)
    accounts = {a.id: a for a in Account.query.filter(Account.id.in_({c.account_id for c in usable}))}
    out = {}
    for ch in usable:
        account = accounts.get(ch.account_id)
        out.setdefault(str(row_key(ch)), []).append({
            'channel_id': ch.id,
            'channel_name': ch.name,
            'account_id': ch.account_id,
            'account_name': account.name if account is not None else '',
            'account_color': account.color if account is not None else None,
            'health_score': ch.health_score,
            'manual_health_adjustment': ch.manual_health_adjustment,
            'health_score_sample_count': ch.health_score_sample_count,
            'off': ch.id in kept_off,
        })
    return out


#: The columns a game's check page offers, in their default order (mockup 77): the group page's,
#: without its two participation switches, with Last checked last.
COLUMNS = ['status', 'score', 'res', 'bitrate', 'shot', 'account', 'fps', 'audio', 'framePct', 'drops', 'tested']
COLUMNS_OFF = ['fps', 'audio', 'framePct', 'drops']
SECTIONS = ['summary', 'channels']


def page_context(event, cfg: dict, now: datetime) -> dict:
    """Everything templates/sports_game_check.html renders: the game, its league and its word for a
    game, its rows and head, and the league page's Record / Manage recording for it."""
    from flask import url_for
    from . import check_line
    from .channel_groups import ROW_PAGE_SIZES, read_row_page_size
    from .database import RecordingProfile, SportsLeague, UserPref
    from .routes.recordings import read_section_pref
    from .sports_data import event_game_name
    from .sports_view import event_noun, game_record_row
    from .tz_utils import format_local, get_display_tz, is_24h
    import json
    from .channel_tester import get_status
    from .tester_view import with_live
    league = db.session.get(SportsLeague, event.league_id)
    one = event_noun(league, event)
    start = gc.game_start(event)
    top = head(event, cfg, now)
    # group-detail.js saves both under group_detail_*_<key>; this page's key is 'game'.
    col_pref = db.session.get(UserPref, 'group_detail_columns_game')
    return {
        'event': event, 'league': league, 'one': one, 'game': event_game_name(event),
        'start_label': format_local(start, 'day_datetime') if start else '',
        'payload': rows(event, cfg, now), 'head': top,
        # What the shared Channels card and live card read (channels/_check_*.html).
        'is_game': True, 'is_stored': False, 'is_system': False,
        '_live': top['running'] is not None, 'tester_status': with_live(get_status()),
        'pass_json': pass_json(top['pass']), 'PASS': gc.PASS_STATES,
        'record_row': game_record_row(event, league, one, now, get_display_tz(), is_24h()) if league else {},
        'profiles': RecordingProfile.query.order_by(RecordingProfile.name).all(),
        'columns': COLUMNS, 'columns_off': COLUMNS_OFF,
        'column_pref': json.loads(col_pref.value) if col_pref and col_pref.value else None,
        'row_page_size': read_row_page_size(),
        'row_page_sizes': list(ROW_PAGE_SIZES),
        'sections': SECTIONS, 'section_pref': read_section_pref('group_detail_sections_game'),
        'section_pref_phone': read_section_pref('group_detail_sections_game_phone'),
        'league_url': url_for('sports.league_page', league_id=league.id) if league else url_for('sports.sports_page'),
        # A check of this game waiting for the tester (app/check_line.py, dev/changelog/1900).
        'check_waiting': check_line.page_view(check_line.for_event(event.id)),
    }


def pass_json(view: dict) -> dict:
    """game_check.pass_view()'s answer for the page's script: its times as UTC ISO strings, its
    turns left out (the rows carry what the page draws from them, the bar its counts)."""
    from .fmt_utils import iso_or_none
    return {**{k: v for k, v in view.items() if k != 'turns'},
            'started_at': iso_or_none(view['started_at']), 'ended_at': iso_or_none(view['ended_at'])}


def head(event, cfg: dict, now: datetime) -> dict:
    """The page's head: the game's last pass (game_check.pass_view()), its bar
    (game_check.pass_counts()), the run holding the tester when it is this game's, and the
    recordings of the game whose own check counts as this game's."""
    from .duplicate_streams import stream_keys
    held = gc.held_recording_ids(event)
    live = gc.running_pass(event.id, held)
    view = gc.pass_view(event, live is not None)
    # Counted in streams, as the rows are (dev/changelog/2189).
    streams = stream_keys([t.get('channel_id') for t in view['turns']])
    return {'pass': view, 'counts': gc.pass_counts(view['turns'], streams), 'running': live,
            'recording_ids': held}
