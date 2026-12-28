"""What ChannelBin knows of the channels a ChannelBin TV lists, for the marks its TV guide can
draw: health, the last health check, what the picture measured, how many copies there are, whether
a connection is free, and what is being recorded (`GET /api/player/v1/facts`, docs/player-api.md,
dev/changelog/2318).

Read-only, and separate from the channel list on purpose: the list's version is a hash of what it
holds, so a health score in it would make every TV fetch the whole list again after each check.
Nothing here decides anything about a play.

A merged channel's facts are those of the member a play would start from (serving_member()), as
the TV Guide's row on the website reads them; any other's are those of the account's row a play
would start on, so a login with accounts of its own never hears of another's. A sports, Up next or
picture-in-picture channel is on no channel until it is tuned to, so it has no facts and is left
out, as is a merged channel with nothing it may play.

`whole` is the login's `full_refusals` at home and never on the public port (routes/player_api.py):
the names of the accounts, why a check failed and what is being recorded are the owner's, so only
such a login's TV is told them.
"""
from datetime import datetime, timedelta

from . import output_feed

RECORDING_SCHEDULED = 'scheduled'
RECORDING_NOW = 'recording'
RECORDING_DONE = 'recorded'
RECORDING_FAILED = 'failed'


def _recording_state(status: str):
    """A recording's status as the TV draws it, None for one that is not drawn."""
    from . import database as d
    states = {
        d.REC_STATUS_SCHEDULED: RECORDING_SCHEDULED,
        d.REC_STATUS_IN_PROGRESS: RECORDING_NOW, d.REC_STATUS_PAUSED: RECORDING_NOW,
        d.REC_STATUS_RETRYING: RECORDING_NOW,
        d.REC_STATUS_CONCATENATING: RECORDING_DONE, d.REC_STATUS_ANALYZING: RECORDING_DONE,
        d.REC_STATUS_CONVERTING: RECORDING_DONE, d.REC_STATUS_COMPLETED: RECORDING_DONE,
        d.REC_STATUS_FAILED: RECORDING_FAILED, d.REC_STATUS_ABORTED: None,
    }
    if status not in states:
        raise ValueError(f'Unknown recording status "{status}"')
    return states[status]


def _format(test) -> str:
    """'1080p60' from what a check measured, '' when it measured no size."""
    from .normalize import format_label
    try:
        width, height = (int(n) for n in (test.resolution or '').lower().split('x'))
    except ValueError:
        return ''
    return format_label(width, height, round(test.fps) if test.fps else None, bool(test.interlaced))


def _audio(test) -> str:
    from .normalize import channels_label
    codec = (test.audio_codec or '').upper()
    return ' '.join(filter(None, [codec, channels_label(test.audio_channels) if test.audio_channels else '']))


def _recordings_by_feed(channel_of: dict, cfg, now: datetime) -> dict:
    """{feed id: [{start, stop, state}]} of what is recorded on each row from now on, matched to
    a row as the TV Guide matches it (recording_match). One query. The times are the program's
    own when the recording knows them, so its padding does not mark the programs beside it."""
    from .accounts import normalize_url
    from .database import Recording
    from .player_api import utc_text
    from .recording_match import build_rec_indexes, candidate_recs
    recs = Recording.query.filter(Recording.stop_time > now,
                                  Recording.start_time < now + timedelta(days=output_feed.guide_days(
                                      output_feed.feed_config(cfg)))).order_by(Recording.start_time).all()
    recs = [r for r in recs if _recording_state(r.status) is not None]
    indexes = build_rec_indexes(recs)
    out = {}
    for row, channel in channel_of.values():
        group = row.row if _is_merged(row) else None
        # A plain channel's recordings are on the row it is listed as, whichever row plays.
        channel = channel if group is not None else row.row
        # A URL is only asked about for a recording made from one, which knows no channel.
        url = normalize_url(channel.stream_url, channel.account, cfg) if indexes[2] else ''
        found = {r.id: r for r in candidate_recs(indexes, channel, url, group)}
        if found:
            out[row.feed_id] = [
                {'start': utc_text(r.program_start_time if _knows_program(r) else r.start_time),
                 'stop': utc_text(r.program_stop_time if _knows_program(r) else r.stop_time),
                 'state': _recording_state(r.status)} for r in found.values()]
    return out


def _is_merged(row) -> bool:
    return row.kind in (output_feed.KIND_GROUP, output_feed.KIND_DYNAMIC_GROUP)


def _knows_program(rec) -> bool:
    return bool(rec.program_start_time and rec.program_stop_time)


def _built(cfg, login, whole: bool, now: datetime) -> tuple:
    """({feed id as text: facts}, {feed id as text: the accounts a play of it may use}, {feed id
    as text: the provider channel rows it may play}). A fixed number of queries however many
    channels the login has."""
    from .channel_groups import (blocked_account_ids_now, effective_score, recording_members,
                                 serving_member)
    from .database import Account
    from .duplicate_streams import playable_rows_by_stream
    from .fmt_utils import test_result_word
    from .health_bands import BAND_NAMES, UNTESTED, UNTESTED_LABEL, band_for, resolve_bands
    from .player_api import utc_text
    from .routes.channel_tests import _test_status_label
    from .test_lookup import latest_finished_tests_by_channel, latest_tests_by_channel

    rows = output_feed.catalog(cfg, login=login)
    groups = [r for r in rows if _is_merged(r)]
    singles = [r for r in rows if r.kind in (output_feed.KIND_CHANNEL, output_feed.KIND_DYNAMIC)]
    allowed = output_feed.play_accounts(output_feed.feed_config(cfg), login.accounts)

    def may(account_id) -> bool:
        return allowed is None or account_id in allowed

    # What each group may play from, its members on a blocked account too: those are not played,
    # but the copies they have on other accounts are (output_feed._group_play()).
    pools = {r.feed_id: [m for m in recording_members(r.row.memberships) if may(m.account_id)]
             for r in groups}
    copies_of = playable_rows_by_stream([r.row for r in singles] + [m for ms in pools.values() for m in ms], cfg)
    channel_of, accounts_of, count_of, rows_of = {}, {}, {}, {}
    for r in singles:
        # The rows a play of it walks, in its order (output_feed._channel_play()).
        ways = [r.row] + [c for c in copies_of.get(r.row.provider_channel_id, ()) if c.id != r.row.id]
        ways = [c for c in ways if may(c.account_id)]
        if not ways:
            continue
        channel_of[r.feed_id] = (r, ways[0])
        # Nothing opens a channel none of the accounts lists.
        accounts_of[r.feed_id] = {c.account_id for c in ways} if r.row.stream_carried is not False else set()
        count_of[r.feed_id] = len(accounts_of[r.feed_id])
        rows_of[r.feed_id] = {c.id for c in ways} if r.row.stream_carried is not False else set()
    member_ids = {m.id for ms in pools.values() for m in ms}
    latest = latest_tests_by_channel(member_ids) if member_ids else {}
    blocked = blocked_account_ids_now()
    for r in groups:
        pool = pools[r.feed_id]
        member = (serving_member(r.row, latest, blocked_account_ids=blocked, members=r.members or pool).member
                  if pool else None)
        if member is None:
            continue
        off = {m.provider_channel_id: m.off_account_ids for m in r.row.memberships}
        channel_of[r.feed_id] = (r, member)
        ways = pool + [c for m in pool for c in copies_of.get(m.provider_channel_id, ())
                       if may(c.account_id) and c.account_id not in off.get(m.provider_channel_id, ())]
        accounts_of[r.feed_id] = {c.account_id for c in ways}
        rows_of[r.feed_id] = {c.id for c in ways}
        count_of[r.feed_id] = len(pool)

    ids = {ch.id for _row, ch in channel_of.values()}
    checks = latest_finished_tests_by_channel(ids)
    passed = latest_finished_tests_by_channel(ids, passed_only=True)
    bands = resolve_bands(cfg)
    names = dict(Account.query.with_entities(Account.id, Account.name)) if whole else {}
    recordings = _recordings_by_feed(channel_of, cfg, now) if whole else {}
    facts = {}
    for feed_id, (_row, ch) in channel_of.items():
        score = effective_score(ch) if ch.health_score is not None else None
        band = band_for(score, bands)
        one = {'health': score, 'band': band,
               'band_name': UNTESTED_LABEL if band == UNTESTED else BAND_NAMES[band],
               'check': None, 'format': '', 'bitrate_kbps': None, 'audio': '',
               'copies': count_of[feed_id]}
        check = checks.get(ch.id)
        if check is not None:
            label = _test_status_label(check)
            one['check'] = {'result': label.lower(), 'name': test_result_word(label),
                            'at': utc_text(check.test_ended_at)}
            if whole and check.error_detail:
                one['check']['why'] = check.error_detail
        measured = passed.get(ch.id)
        if measured is not None:
            one['format'], one['audio'] = _format(measured), _audio(measured)
            one['bitrate_kbps'] = round(measured.bitrate_kbps) if measured.bitrate_kbps else None
        if whole:
            one['accounts'] = sorted((names[a] for a in accounts_of[feed_id] if a in names), key=str.lower)
            one['recordings'] = recordings.get(feed_id, [])
        facts[str(feed_id)] = one
    return (facts, {str(feed_id): frozenset(ids) for feed_id, ids in accounts_of.items()},
            {str(feed_id): frozenset(ids) for feed_id, ids in rows_of.items()})


def answer(cfg, login, whole: bool) -> dict:
    """What GET /facts answers. Kept for a minute as the output's other answers are, all but
    `free`: a TV that has just left a channel asks at once, and would be told its own play still
    holds the connection. A channel that is being watched or recorded is free whatever its account
    holds, since a play of it joins that one (output_feed.receiving())."""
    from .connection_limits import SEAT_FREE, seat_standing
    facts, accounts_of, rows_of = output_feed.kept_answer(
        ('player-facts', whole) + output_feed.login_key(login),
        lambda: _built(cfg, login, whole, datetime.utcnow()))
    allowed = output_feed.play_accounts(output_feed.feed_config(cfg), login.accounts)
    standing = seat_standing(frozenset().union(*accounts_of.values()), 'viewer', carriers=allowed)
    free = {a for a, s in standing.items() if s == SEAT_FREE}
    running = output_feed.receiving(frozenset().union(*rows_of.values()))
    return {'whole': whole, 'channels': {fid: {**one, 'free': bool(accounts_of[fid] & free or rows_of[fid] & running)}
                                         for fid, one in facts.items()}}
