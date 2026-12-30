"""Replacing a channel the playlist stopped listing with the row that replaced it.

When a playlist changes source or a provider renumbers, every channel comes back as a new row
and the old rows keep the group memberships, the guide row and the history. This module finds
the same stream on its new row, proposes it, and on the user's yes puts the new channel in the
old one's place and carries what the old one had (dev/docs/DESIGN-channel-successors.md,
dev/changelog/1794).

Three rules hold everything here:

  * **A proposal the user accepts, never something a sync does.** Unrelated backends share
    stream ids by chance (DESIGN-account-providers.md section 2), so nothing moves until a
    person says the two rows are the same channel.
  * **One writer per piece.** Every piece of carried state goes through the function that
    already owns it - set_participation(), set_guide_listings_member(), set_on_output(),
    set_manual_adjustment(), set_hidden_override(), set_channel_key(), set_source_override()
    - and a value the new row already has is never overwritten.
  * **The link is the record.** `channel_replacements` (written here only) says which row
    replaced which, and the new channel's health score reads the old one's observations
    through it (health_recompute.observation_ledger) rather than copying a number that the
    first reset would lose. A delete of the old row moves that history first
    (before_channel_delete), because channel ids are re-issued.
"""
import json
import logging
from datetime import datetime

from . import channel_answers, db
from .accounts import (channel_unlisted, last_sync_bounds, missing_channels_query,
                       normalize_url, unlisted_channel_expr)
from .channel_groups import (PARTICIPATION_FIELDS, carry_account_offs,
                             set_guide_listings_member, set_participation, touch_group)
from .database import (
    Account, Channel, ChannelEvent, ChannelGroup, ChannelGroupEvent, ChannelGroupMember,
    ChannelHealthExclusion, ChannelReplacement, ChannelTest, Recording, RuleMatch,
    add_recording_event,
    CHANNEL_GROUPED, CHANNEL_HEALTH_HISTORY_CARRIED,
    CHANNEL_NEEDING_STATUSES, CHANNEL_REPLACED, CHANNEL_UNGROUPED,
    EPG_KEY_ACCEPTED, EPG_KEY_REJECTED, GROUP_MEMBER_REPLACED, RECORDING_REPOINTED,
    REC_STATUS_SCHEDULED, REPLACE_MATCH_PICKED, REPLACE_MATCH_STREAM_ID, REPLACE_MATCH_URL,
)
from .db_utils import chunked, retry_on_locked
from .fmt_utils import counted, iso_or_none
from .url_utils import mask_creds

log = logging.getLogger(__name__)

# ── What a replacement can carry (section 8.2) ──────────────────────────────────────────────
#
# Group membership and a guide-listings pin are not here: they are the replacement itself
# and always move (section 8.1).
CARRY_HEALTH = 'health'
CARRY_GUIDE = 'guide'
CARRY_NOTES = 'notes'
CARRY_ADJUSTMENT = 'adjustment'
CARRY_PROFILE = 'profile'
CARRY_PACE = 'pace'
CARRY_TEST_SWITCH = 'test_switch'
CARRY_HIDE = 'hide'
CARRY_EPG = 'epg'
CARRY_PIP = 'pip'
CARRY_SCHEDULED = 'scheduled'

CARRY_PIECES = (CARRY_HEALTH, CARRY_GUIDE, CARRY_NOTES, CARRY_ADJUSTMENT, CARRY_PROFILE,
                CARRY_PACE, CARRY_TEST_SWITCH, CARRY_HIDE, CARRY_EPG, CARRY_PIP,
                CARRY_SCHEDULED)

CARRY_LABELS = {
    CARRY_HEALTH: 'health history',
    CARRY_GUIDE: 'own guide row',
    CARRY_NOTES: 'notes',
    CARRY_ADJUSTMENT: 'manual health adjustment',
    CARRY_PROFILE: 'default recording profile',
    CARRY_PACE: 'pace',
    CARRY_TEST_SWITCH: 'health check switch',
    CARRY_HIDE: 'hide setting',
    CARRY_EPG: 'EPG choices',
    CARRY_PIP: 'picture-in-picture channels',
    CARRY_SCHEDULED: 'scheduled recordings',
}

#: The three Remove Duplicate Channels paths carry what they always carried, through the same
#: writers (section 10): no link and no health history, since the two rows are one stream at
#: the same time rather than an old row and its successor.
DEDUP_PIECES = frozenset({CARRY_GUIDE, CARRY_TEST_SWITCH, CARRY_SCHEDULED})

# What happened to one piece, as `ChannelReplacement.carried` and the events record it. A
# piece the old channel had nothing for is left out of the record altogether.
CARRIED = 'carried'
KEPT_OWN = 'kept_own'       # the new channel has its own value, which is never overwritten
NOT_ASKED = 'not_asked'     # the user left the piece unchecked
WAITING = 'waiting'         # could not be done now (an EPG source mid-refresh); says why

#: `ChannelHealthExclusion.action` for a recording's post-process check that landed after the
#: accept, when the recording moves onto the new channel at a delete (_move_history).
EXCLUDED_PAST_CUTOFF = 'past_cutoff'

#: Where the accept came from, for the events.
SURFACE_REVIEW = 'review'
SURFACE_CHANNEL = 'channel_page'
SURFACE_REPOINT = 'repoint'
SURFACE_DEDUP = 'dedup'


class ReplaceRefused(ValueError):
    """An accept the server will not do, with the sentence to show the user."""


# ── Detection and matching (sections 3 and 4) ───────────────────────────────────────────────

def replaced_old_ids(channel_ids=None) -> set:
    """Ids of channels that are the old side of a live replacement."""
    q = db.session.query(ChannelReplacement.old_channel_id).filter(
        ChannelReplacement.old_channel_id.isnot(None))
    if channel_ids is None:
        return {cid for (cid,) in q.all()}
    out = set()
    for chunk in chunked(sorted(set(channel_ids)), 500):
        out.update(cid for (cid,) in q.filter(ChannelReplacement.old_channel_id.in_(chunk)))
    return out


def guide_successor_id(channel_id):
    """The channel that took `channel_id`'s own guide row in a live replacement, or None: no
    replacement, or one where the new channel kept a row of its own or the user left the guide
    row unchecked. What output_feed.successor_feed_id() answers an old feed id with
    (section 8.3)."""
    link = ChannelReplacement.query.filter_by(old_channel_id=channel_id).first()
    if link is None:
        return None
    try:
        carried = json.loads(link.carried or '{}')
    except ValueError:
        log.warning('Replacement %d: unreadable carried record', link.id)
        return None
    return link.new_channel_id if carried.get(CARRY_GUIDE) == CARRIED else None


def stranded_channels(bounds=None, *, group_id=None):
    """Channels that are unlisted (accounts.channel_unlisted) and still hold something a
    replacement would move - a group membership or a guide row - and have not been replaced.
    A fixed number of queries whatever the size (section 4, Cost)."""
    if bounds is None:
        bounds = last_sync_bounds()
    ids = stranded_ids(bounds, group_id)
    if not ids:
        return []
    out = []
    for chunk in chunked(sorted(ids), 400):
        out += Channel.query.filter(Channel.id.in_(chunk)).all()
    return sorted(out, key=lambda c: (c.name or '', c.id))


def stranded_ids(bounds=None, group_id=None) -> set:
    """Ids of the channels stranded_channels() lists. Driven from what they hold - the
    membership rows and the guide rows, a few thousand at most - and tested for unlisted in
    Python with channel_unlisted()'s own rule: as one SQL predicate SQLite walks every
    channel of every synced account instead (150 ms over prod's 183,000, against 5 ms this
    way, measured on the dev instance's copy 2026-11-28), and the menu asks on every page."""
    if bounds is None:
        bounds = last_sync_bounds()
    if not bounds:
        return set()
    cols = (Channel.id, Channel.account_id, Channel.last_seen_at)
    held = db.session.query(*cols).join(ChannelGroupMember,
                                        ChannelGroupMember.channel_id == Channel.id)
    if group_id is not None:
        held = held.filter(ChannelGroupMember.group_id == group_id)
    else:
        # The row a guide row shows as, like a member's: another account's row of the
        # stream going unlisted takes nothing away from the guide.
        from .channel_groups import own_guide_row_expr
        held = held.union(db.session.query(*cols).filter(own_guide_row_expr()))
    # duplicated from accounts.channel_unlisted() - the same rule over (id, account, seen)
    # tuples rather than Channel rows; keep the three spellings in step.
    ids = {cid for cid, aid, seen in held.all()
           if bounds.get(aid) is not None and seen is not None and seen < bounds[aid]}
    return ids - replaced_old_ids(ids) if ids else ids


def _provider_of(account_ids) -> dict:
    ids = list(account_ids)
    if not ids:
        return {}
    return dict(db.session.query(Account.id, Account.provider_id).filter(Account.id.in_(ids)).all())


def match_kind(old, cand, providers) -> str | None:
    """Why `cand` is the same stream as `old`, or None (section 4). The provider key needs both
    ids and either one account or two accounts on one provider; the URL key is today's Re-point
    match and works on any account. `Channel.stream_id` is never a key."""
    if (old.provider_stream_id and cand.provider_stream_id == old.provider_stream_id
            and (cand.account_id == old.account_id
                 or (providers.get(old.account_id) is not None
                     and providers.get(old.account_id) == providers.get(cand.account_id)))):
        return REPLACE_MATCH_STREAM_ID
    if cand.stream_url == old.stream_url:
        return REPLACE_MATCH_URL
    return None


def proposals(olds, bounds=None) -> dict:
    """{old channel id: [(candidate Channel, match kind), ...]} for every channel in `olds`.

    A candidate is listed, is not the old channel, is not itself the old side of a
    replacement, and is the same stream by match_kind(). Two queries for the candidates
    however many old channels there are (provider stream ids, then URLs), chunked, never one
    per channel. Sorted by account then name, so a page and the server see one order."""
    olds = list(olds)
    if not olds:
        return {}
    if bounds is None:
        bounds = last_sync_bounds()
    psids = sorted({c.provider_stream_id for c in olds if c.provider_stream_id})
    urls = sorted({c.stream_url for c in olds if c.stream_url})
    # NOT of an unknown is unknown in SQL, so a NULL last_seen_at is named as listed here, the
    # way channel_unlisted() reads it.
    listed = (db.or_(Channel.last_seen_at.is_(None), db.not_(unlisted_channel_expr(bounds)))
              if bounds else db.true())
    found = {}
    for column, values in ((Channel.provider_stream_id, psids), (Channel.stream_url, urls)):
        for chunk in chunked(values, 400):
            for ch in Channel.query.filter(column.in_(chunk), listed).all():
                found[ch.id] = ch
    taken = replaced_old_ids(found.keys())
    providers = _provider_of({c.account_id for c in olds} | {c.account_id for c in found.values()})
    # Each old channel is compared only with the candidates that share one of its two keys:
    # every old against every candidate was 560,000 comparisons and 1.5 s for prod's 260.
    by_psid, by_url = {}, {}
    for cand in found.values():
        if cand.provider_stream_id:
            by_psid.setdefault(cand.provider_stream_id, []).append(cand)
        if cand.stream_url:
            by_url.setdefault(cand.stream_url, []).append(cand)
    out = {}
    for old in olds:
        rows = []
        near = {c.id: c for c in by_psid.get(old.provider_stream_id, []) if old.provider_stream_id}
        near.update((c.id, c) for c in by_url.get(old.stream_url, []) if old.stream_url)
        for cand in near.values():
            if cand.id == old.id or cand.id in taken:
                continue
            kind = match_kind(old, cand, providers)
            if kind is not None:
                rows.append((cand, kind))
        rows.sort(key=lambda r: (r[0].account_id != old.account_id, r[0].account_id,
                                 (r[0].name or '').lower(), r[0].id))
        out[old.id] = rows
    return out


def for_target(rows, old, target):
    """The proposals the review's "Replace with channels from" choice leaves (section 4):
    None is every one, 'own' the old channel's own account, an int that account."""
    if target is None:
        return list(rows)
    want = old.account_id if target == 'own' else int(target)
    return [r for r in rows if r[0].account_id == want]


def single_match_pairs(props, olds, target):
    """[(old id, new id)] for every old channel with exactly one proposal under `target` -
    what a bulk accept takes. A channel with several is left for the user to choose, and one
    with none for the user to pick (section 4): neither is ever chosen for them."""
    pairs = []
    for old in olds:
        rows = for_target(props.get(old.id, []), old, target)
        if len(rows) == 1:
            pairs.append((old.id, rows[0][0].id))
    return pairs


# ── The replacement itself (section 8) ──────────────────────────────────────────────────────

def _account_name(channel):
    return channel.account.name if channel.account is not None else 'a deleted account'


def _who(channel):
    return f'"{channel.name}" ({_account_name(channel)})'


def _recording_enabled_counts(group_ids):
    if not group_ids:
        return {}
    rows = (db.session.query(ChannelGroupMember.group_id, db.func.count(ChannelGroupMember.id))
            .filter(ChannelGroupMember.group_id.in_(list(group_ids)),
                    ChannelGroupMember.recording_enabled.is_(True))
            .group_by(ChannelGroupMember.group_id).all())
    return {gid: n for gid, n in rows}


def _move_memberships(old, new, result):
    """Section 8.1: a group's member moves to the new channel only while the old channel is
    the row the member shows as. A member is a provider channel: one shown as another
    account's row of the stream stays where it is, since the stream is still carried, and a
    new channel that is the same stream moves nothing. A swap changes the member's provider
    channel in place, so its position, both switches and its account answers are the
    member's and are not written; a merge (the new channel is already in the group) removes
    the old membership and carries each switch that was on for it and off for the new one
    through set_participation(), and its account answers through carry_account_offs().
    Nothing is turned off either way. A merge of two recording-enabled members leaves one where there were
    two, but it never leaves a group that had one with none, which is the guide invariant -
    asserted, not assumed."""

    from .channel_groups import _streams_of
    new_stream = _streams_of([new.id]).get(new.id)
    # The fold writes a row's provider channel in SQL: read both rows' again.
    db.session.expire(new, ['provider_channel_id', 'group_memberships'])
    db.session.expire(old, ['provider_channel_id', 'group_memberships'])
    old_pc = old.provider_channel_id
    if new_stream is not None and new_stream == old.provider_channel_id:
        # The same channel under a new row (a provider that renumbered its playlist): the
        # groups already hold it and nothing moves. Each is named, so its timeline says the
        # row changed and its scheduled recordings are restamped onto the new one.
        for m in old.group_memberships:
            group = m.group
            db.session.add(ChannelGroupEvent(
                group_id=group.id, channel_id=new.id, event_type=GROUP_MEMBER_REPLACED,
                detail=(f'{_who(old)} replaced by {_who(new)}. Both are the same channel, so '
                        'its place and switches in the merged channel did not change'),
                extra_data=json.dumps({
                    'old_channel_id': old.id, 'new_channel_id': new.id, 'merged': False,
                    'same_channel': True, 'surface': result['surface']})))
            result['groups'].append({'id': group.id, 'name': group.name, 'merged': False})
        return
    memberships = ([m for m in old.group_memberships if m.channel_id == old.id]
                   if new_stream is not None else [])
    group_ids = {m.group_id for m in memberships}
    before = _recording_enabled_counts(group_ids)
    existing = {m.group_id: m for m in ChannelGroupMember.query.filter(
        ChannelGroupMember.provider_channel_id == new_stream,
        ChannelGroupMember.group_id.in_(list(group_ids))).all()} if group_ids else {}
    for m in memberships:
        group = m.group
        touch_group(group)
        kept = existing.get(m.group_id)
        if kept is None:
            m.provider_channel_id = new_stream  # provider-channel-write-ok: a group member's pointer, not a channel row's
            merged = False
        else:
            for field in PARTICIPATION_FIELDS:
                if getattr(m, field) and not getattr(kept, field):
                    set_participation(kept, field, True, surface='replace')
            # An account turned off for the old channel stays off for the one it became.
            carry_account_offs(kept, [m])
            db.session.delete(m)  # hidden-recompute-ok: replace() recomputes both channels after every move
            merged = True
        detail = f'{_who(old)} replaced by {_who(new)}'
        if merged:
            detail += (f'. {new.name} was already in the merged channel, so the two were merged and '
                       'any switch that was on for the old one is on for it')
        db.session.add(ChannelGroupEvent(
            group_id=group.id, channel_id=new.id, event_type=GROUP_MEMBER_REPLACED,
            detail=detail, extra_data=json.dumps({
                'old_channel_id': old.id, 'new_channel_id': new.id, 'merged': merged,
                'surface': result['surface']})))
        db.session.add(ChannelEvent(
            channel_id=old.id, event_type=CHANNEL_UNGROUPED,
            detail=f'Removed from merged channel "{group.name}" - replaced by {_who(new)}'))
        if not merged:
            db.session.add(ChannelEvent(
                channel_id=new.id, event_type=CHANNEL_GROUPED,
                detail=f'Added to merged channel "{group.name}" in place of {_who(old)}'))
        result['groups'].append({'id': group.id, 'name': group.name, 'merged': merged})
    db.session.flush()
    # The member rows moved under both channels' collections; read them again from the table.
    db.session.expire(old, ['group_memberships'])
    db.session.expire(new, ['group_memberships'])
    for gid in group_ids:
        group = db.session.get(ChannelGroup, gid)
        db.session.expire(group, ['memberships'])
        # The pin names a provider channel: the old row's, while the membership was its.
        if (group.guide_listings_provider_channel_id is not None
                and group.guide_listings_provider_channel_id == old_pc):
            set_guide_listings_member(group, new, reason='replaced')
    after = _recording_enabled_counts(group_ids)
    emptied = [gid for gid in group_ids if before.get(gid, 0) and not after.get(gid, 0)]
    if emptied:
        raise RuntimeError(f'A replacement left merged channels {emptied} with nothing switched on for '
                           'recording; it only ever keeps or turns on switches')


def _sole_carrier(old) -> bool:
    """Whether `old` is the only row of its provider channel: what a replacement of one
    account's row asks before it moves something held for the stream itself. False for a row
    that names no provider channel yet."""
    if old.provider_channel_id is None:
        return False
    return db.session.query(Channel.id).filter(
        Channel.provider_channel_id == old.provider_channel_id, Channel.id != old.id).first() is None


def _carry_guide(old, new, result, surface=None):
    """The old channel's own guide row (section 8.2): the new one takes it, in the same sort
    slot, and the old one gives it up either way, since a row on a channel the playlist no
    longer lists records nothing. The IPTV output switch goes with the row (section 8.3).

    A place on the IPTV output is a provider channel's (dev/changelog/2036), so it is carried
    from the old row's provider channel to the new row's. The guide row is the provider
    channel's too (dev/changelog/2043). Nothing moves when the two rows are one stream,
    which holds the row already. While another account still carries the old stream, the old
    channel keeps its guide row and its place on the output through that account, and the
    new channel is given a row of its own in the same slot. Otherwise the row leaves the
    old stream for the new one.

    Remove Duplicate Channels (SURFACE_DEDUP) is the exception to "keeps": the person asked
    for the old channel's guide row to go, so it leaves the old stream whoever carries it."""
    if not old.in_guide:
        return None
    from .output_arrangement import carry_item
    from .output_feed import (KIND_CHANNEL, channel_on_output, feed_id_for_channel, set_on_output,
                              swap_lineup_id)
    old_pc, new_pc = old.provider_channel_id, new.provider_channel_id
    if old_pc is not None and old_pc == new_pc:
        return KEPT_OWN
    shared = surface != SURFACE_DEDUP and old_pc is not None and not _sole_carrier(old)
    moves = old_pc is not None and new_pc is not None and not shared
    was_on = channel_on_output(old_pc)
    # Its place on the IPTV output too, so the player's number and folder hold; a new channel
    # that already had a place keeps its own (DESIGN-output-feed.md 16.1, dev/changelog/1797).
    if moves:
        carry_item(feed_id_for_channel(old_pc), feed_id_for_channel(new_pc))
    state = KEPT_OWN
    if not new.in_guide:
        # Each login's channel list follows the row; a new channel that already had a row of
        # its own has its own place in them, and the old id leaves them when its row is
        # deleted (output_arrangement.forget_items()).
        if moves:
            result['lineup_logins'] = swap_lineup_id(feed_id_for_channel(old_pc),
                                                     feed_id_for_channel(new_pc))
        channel_answers.give_guide_row(
            new, old.guide_sort_order,
            detail=f'Added to guide at position {old.guide_sort_order}, in place of {_who(old)}')
        if moves and was_on != channel_on_output(new_pc):
            db.session.flush()
            set_on_output(KIND_CHANNEL, new_pc, was_on,
                          why=f'carried over from {_who(old)}, which it replaced')
        result['on_output'] = was_on
        state = CARRIED
    if not shared:
        channel_answers.take_guide_row(
            old, detail=f'Removed from guide - {_who(new)} took its place')
    if moves:
        # The old provider channel's id, which is what its feed id carries.
        result['old_feed_ids'].append(old_pc)
    return state


def _carry_epg(old, new, cfg, result):
    """EPG keys, time offsets and the source override (section 8.2), each only into a source
    the new channel's account reads and where the new channel has no answer of its own. An
    offset goes only where both channels read one id of the source's file, since it is a fact
    about that schedule (dev/changelog/2289). An ignored key
    names the old row's own provider id and means nothing on another row, so it stays.

    The answers are the provider channel's (dev/changelog/2039), so they move only when the
    replaced row was its stream's one row: while another account carries the stream, what a
    person said about its guide stays with the stream."""
    from .database import EpgChannelKey, EpgSource, ProviderChannel
    from .epg_sources import (case_sensitive_matching, channel_offsets, reads_same_schedule,
                              refreshing_source_names, reject_name_match, set_channel_key,
                              set_channel_offset, set_source_override, subscriptions_for)
    old_pc, new_pc = _guide_channel(old), _guide_channel(new)
    if old_pc is None or new_pc is None or old_pc == new_pc or _other_rows(old):
        return None
    keys = EpgChannelKey.query.filter(
        EpgChannelKey.provider_channel_id == old_pc,
        EpgChannelKey.status.in_([EPG_KEY_ACCEPTED, EPG_KEY_REJECTED])).all()
    overrides = dict(db.session.query(
        ProviderChannel.id, ProviderChannel.epg_source_override_id).filter(
        ProviderChannel.id.in_([old_pc, new_pc])))
    override_id = overrides.get(old_pc)
    reads = set(subscriptions_for([new.account_id]).get(new.account_id, []))
    offsets = channel_offsets(reads, [old_pc, new_pc])
    moved = {sid: m for (pc, sid), m in offsets.items() if pc == old_pc}
    if not keys and not moved and override_id is None:
        return None
    case_sensitive = case_sensitive_matching(cfg)
    have = {k.source_id for k in EpgChannelKey.query.filter(
        EpgChannelKey.provider_channel_id == new_pc).all()}
    states = []
    for key in keys:
        source = db.session.get(EpgSource, key.source_id)
        if source is None or source.id not in reads:
            continue
        if source.id in have:
            states.append(KEPT_OWN)
            continue
        if refreshing_source_names([new.account_id], [source.id]):
            states.append(WAITING)
            result['waiting'].append(f'EPG source "{source.name}" is refreshing')
            continue
        if key.status == EPG_KEY_ACCEPTED:
            set_channel_key(new, source, key.key, case_sensitive=case_sensitive,
                            origin=key.origin, matched_on=key.matched_on)
        else:
            reject_name_match(new.id, source.id, key.matched_on)
        result['epg_touched'] = True
        states.append(CARRIED)
    for source_id, minutes in sorted(moved.items()):
        source = db.session.get(EpgSource, source_id)
        if source is None:
            continue
        if refreshing_source_names([new.account_id], [source_id]):
            states.append(WAITING)
            result['waiting'].append(f'EPG source "{source.name}" is refreshing')
        elif (new_pc, source_id) in offsets:
            states.append(KEPT_OWN)
        elif reads_same_schedule(old, new, source_id, case_sensitive):
            set_channel_offset(new, source, minutes, case_sensitive=case_sensitive)
            result['epg_touched'] = True
            states.append(CARRIED)
    if override_id is not None and override_id in reads:
        if overrides.get(new_pc) is not None:
            states.append(KEPT_OWN)
        elif refreshing_source_names([new.account_id], [override_id]):
            states.append(WAITING)
            result['waiting'].append('the chosen EPG source is refreshing')
        else:
            set_source_override(new, db.session.get(EpgSource, override_id),
                                case_sensitive=case_sensitive)
            result['epg_touched'] = True
            states.append(CARRIED)
    if not states:
        return None
    for state in (CARRIED, WAITING, KEPT_OWN):
        if state in states:
            return state
    return None


def _guide_channel(channel):
    """The provider channel a row's guide answers belong to, asked of the table: the fold's
    recompute writes the column in SQL."""
    return db.session.query(Channel.provider_channel_id).filter(
        Channel.id == channel.id).scalar()


def _other_rows(channel) -> bool:
    """Whether another row carries this row's stream."""
    pc = _guide_channel(channel)
    return pc is not None and db.session.query(Channel.id).filter(
        Channel.provider_channel_id == pc, Channel.id != channel.id).first() is not None


def _move_scheduled(old, new, cfg, *, plain, moved_groups, result):
    """Scheduled recordings that name the old channel (section 8.2). `plain` moves the ones on
    the channel itself (the scheduled piece); a group recording stamped to the old member moves
    whenever its group moved, so the old row does not hold up a later delete. A recording that
    is running or over is never touched. The rule ledger's picks move with their recording."""
    rows = Recording.query.filter(Recording.channel_id == old.id,
                                  Recording.status == REC_STATUS_SCHEDULED).all()
    fresh_url = normalize_url(new.stream_url, new.account, cfg)
    moved, plain_moved = [], []
    for rec in rows:
        if rec.group_id is None and not plain:
            continue
        if rec.group_id is not None and rec.group_id not in moved_groups:
            continue
        old_url = rec.url
        rec.channel_id = new.id
        rec.url = fresh_url
        add_recording_event(
            rec.id, RECORDING_REPOINTED,
            detail=(f'Channel {_who(old)} replaced by {_who(new)}; the recording moved with it '
                    f'({mask_creds(old_url)} -> {mask_creds(fresh_url)})'),
            extra={'old_channel_id': old.id, 'new_channel_id': new.id,
                   'old_url': mask_creds(old_url), 'new_url': mask_creds(fresh_url)})
        moved.append(rec.id)
        if rec.group_id is None:
            plain_moved.append(rec.id)
    # The listing a scheduled recording was made from names the channel too; a moved group
    # recording's listing comes from the same channel.
    if (old.provider_channel_id is not None and new.provider_channel_id is not None
            and old.provider_channel_id != new.provider_channel_id):
        Recording.query.filter(Recording.source_provider_channel_id == old.provider_channel_id,
                               Recording.status == REC_STATUS_SCHEDULED,
                               db.or_(Recording.id.in_(moved) if moved else db.false(),
                                      Recording.group_id.in_(list(moved_groups))
                                      if moved_groups else db.false())
                               ).update({'source_provider_channel_id': new.provider_channel_id},
                                        synchronize_session=False)
    if moved:
        RuleMatch.query.filter(RuleMatch.channel_id == old.id,
                               RuleMatch.recording_id.in_(moved)).update(
            {'channel_id': new.id,
             # provider-channel-write-ok: the rule pick's pointer follows its row
             'provider_channel_id': new.provider_channel_id}, synchronize_session=False)
    result['moved_recordings'] = moved
    return plain_moved


def replace(old, new, options, surface, *, cfg, link=None, health=None):
    """Put `new` in `old`'s place and carry what `options` asks for. Mutates and adds events;
    does NOT commit (the caller's retry_on_locked unit owns that, with no non-idempotent side
    effect inside it). `options` is the set of CARRY_* pieces left checked. Returns a dict the
    caller hands to after_commit() and summary(): what moved, what each piece did, and what
    must happen once the commit has landed.

    Not here, because they are the accept's: the link row, the health recompute and the
    validation. The Remove Duplicate Channels paths call this with DEDUP_PIECES and no link.
    `health` is the accept's answer for the health piece, recorded with the rest so the events
    name it."""
    options = set(options or ())
    result = {
        'surface': surface, 'old_id': old.id, 'new_id': new.id, 'groups': [],
        'carried': {}, 'waiting': [], 'pip_rows': set(), 'old_feed_ids': [], 'lineup_logins': [],
        'on_output': False, 'moved_recordings': [], 'epg_touched': False,
    }
    carried = result['carried']
    if health is not None:
        carried[CARRY_HEALTH] = health

    def record(piece, state):
        if state is not None:
            carried[piece] = state if piece in options else NOT_ASKED

    _move_memberships(old, new, result)
    moved_groups = {g['id'] for g in result['groups']}
    # Its row in each dynamic category on the IPTV output goes to the new channel, so the feed
    # id a player has there keeps playing (DESIGN-output-feed.md 17.4).
    # A member is the stream, so it moves only when `old` was the stream's one row: while
    # another account carries it the member stays, and the category's search decides the rest.
    from .channel_collections import carry_member
    sole = _sole_carrier(old)
    if sole:
        carry_member(old.provider_channel_id, new.provider_channel_id)
        # And its places in the owner's own categories, the same way (D24).
        from .output_listings import carry as carry_listings
        carry_listings({old.provider_channel_id: new.provider_channel_id})
    # Its answers keeping it off games go too, as a person's word about the channel that now
    # stands in its place; the next match run marks the new channel's listings
    # (channel_avoids.repoint, dev/changelog/1889).
    from .channel_avoids import repoint
    result['answers_moved'] = repoint(old.id, new.id)

    if CARRY_GUIDE in options:
        record(CARRY_GUIDE, _carry_guide(old, new, result, surface))
    elif old.in_guide:
        record(CARRY_GUIDE, NOT_ASKED)

    if old.notes:
        if CARRY_NOTES in options and not new.notes:
            channel_answers.store(new, notes=old.notes)
        record(CARRY_NOTES, KEPT_OWN if new.notes and new.notes != old.notes else CARRIED)

    if old.manual_health_adjustment or old.manual_health_note:
        state = KEPT_OWN if (new.manual_health_adjustment or new.manual_health_note) else CARRIED
        if CARRY_ADJUSTMENT in options and state == CARRIED:
            from .health_score import set_manual_adjustment
            set_manual_adjustment(new, old.manual_health_adjustment or 0, old.manual_health_note,
                                  why=f'carried over from {_who(old)}, which it replaced',
                                  extra={'carried_from': old.id})
        record(CARRY_ADJUSTMENT, state)

    if old.default_profile_id is not None:
        state = KEPT_OWN if new.default_profile_id is not None else CARRIED
        if CARRY_PROFILE in options and state == CARRIED:
            channel_answers.store(new, default_profile_id=old.default_profile_id)
        record(CARRY_PROFILE, state)

    if old.pace_realtime is not None:
        state = KEPT_OWN if new.pace_realtime is not None else CARRIED
        if CARRY_PACE in options and state == CARRIED:
            channel_answers.store(new, pace_realtime=old.pace_realtime)
        record(CARRY_PACE, state)

    if old.test_enabled and not new.test_enabled:
        if CARRY_TEST_SWITCH in options:
            # The channel-wide switch, not the group-scoped ChannelGroupMember column; only
            # ever turned on.
            channel_answers.store(new, test_enabled=True)
        record(CARRY_TEST_SWITCH, CARRIED)

    if old.hidden_override is not None:
        state = KEPT_OWN if new.hidden_override is not None else CARRIED
        if CARRY_HIDE in options and state == CARRIED:
            from .channel_hiding import set_hidden_override
            set_hidden_override(new, bool(old.hidden_override), surface='replace')
        record(CARRY_HIDE, state)

    if CARRY_EPG in options:
        record(CARRY_EPG, _carry_epg(old, new, cfg, result))
    elif carry_facts([old.id])[old.id]['epg']:
        record(CARRY_EPG, NOT_ASKED)

    if CARRY_PIP in options:
        from .pip_channels import repoint_refs
        # A picture is the stream too, and follows only when `old` was its one row.
        touched = (repoint_refs(old.provider_channel_id, new.provider_channel_id)
                   if sole and new.provider_channel_id is not None
                   and old.provider_channel_id != new.provider_channel_id else set())
        result['pip_rows'] = touched
        if touched:
            record(CARRY_PIP, CARRIED)

    plain_moved = _move_scheduled(old, new, cfg, plain=CARRY_SCHEDULED in options,
                                  moved_groups=moved_groups, result=result)
    if plain_moved:
        record(CARRY_SCHEDULED, CARRIED)
    elif CARRY_SCHEDULED not in options and Recording.query.filter(
            Recording.channel_id == old.id, Recording.status == REC_STATUS_SCHEDULED,
            Recording.group_id.is_(None)).count():
        record(CARRY_SCHEDULED, NOT_ASKED)

    # Losing the last group or guide row can let a deferred hide take effect on the old
    # channel, and gaining one protects the new; the recompute also re-ranks both duplicate
    # clusters, which the after-flush listener does not see for a reassigned membership.
    from . import channel_hiding
    from .provider_channels import with_other_carriers
    channel_hiding.recompute(with_other_carriers([old.id, new.id]))

    if link is not None:
        result['link_id'] = link.id
        words = summary(result)
        for side, channel, other in (('old', old, new), ('new', new, old)):
            detail = (f'Replaced by {_who(new)}' if side == 'old'
                      else f'Took the place of {_who(old)}') + f' - {words}'
            db.session.add(ChannelEvent(
                channel_id=channel.id, event_type=CHANNEL_REPLACED, detail=detail,
                extra_data=json.dumps({'role': side, 'other_channel_id': other.id,
                                       'replacement_id': link.id, 'surface': surface,
                                       'carried': carried, 'groups': result['groups']})))
    return result


def summary(result) -> str:
    """One sentence of what a replacement did, for a toast, an event and the Re-point reply."""
    parts = []
    groups = result['groups']
    if groups:
        names = ', '.join(f'"{g["name"]}"' for g in groups)
        parts.append(f'took its place in {names}')
    carried = [CARRY_LABELS[p] for p in CARRY_PIECES if result['carried'].get(p) == CARRIED]
    if carried:
        parts.append('brought over ' + ', '.join(carried))
    kept = [CARRY_LABELS[p] for p in CARRY_PIECES if result['carried'].get(p) == KEPT_OWN]
    if kept:
        parts.append('kept its own ' + ', '.join(kept))
    if result['waiting']:
        parts.append('not yet: ' + '; '.join(result['waiting']))
    return '; '.join(parts) if parts else 'nothing to move'


def after_commit(results) -> None:
    """The side effects of a replacement, run once its commit has landed and never inside the
    retried unit (section 10): the format re-evaluation of each group a member moved in, the
    picture-in-picture refresh, ending output plays on the old channel's feed id, and the EPG
    findings recheck. Each is logged and never undoes the replacement."""
    if isinstance(results, dict):
        results = [results]
    groups, pip_rows, feed_ids, logins, epg = set(), set(), set(), set(), False
    for r in results:
        groups.update(g['id'] for g in r['groups'])
        pip_rows.update(r['pip_rows'])
        feed_ids.update(r['old_feed_ids'])
        logins.update(r.get('lineup_logins', ()))
        epg = epg or r['epg_touched']
    from .channel_groups import DEFAULT_FAILING_STREAK_THRESHOLD, evaluate_and_reconcile_group
    if groups:
        from .config import load_config
        streak = load_config().get('channel_testing', {}).get(
            'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    for gid in sorted(groups):
        group = db.session.get(ChannelGroup, gid)
        if group is None:
            continue
        try:
            evaluate_and_reconcile_group(group, streak_threshold=streak)
        except Exception:                               # noqa: BLE001 - never undoes the replacement
            log.exception('Merged channel %d: format re-evaluation after a replacement failed', gid)
    from . import output_feed
    for row_id in sorted(pip_rows):
        try:
            output_feed.refresh_pip(row_id)
        except Exception:                               # noqa: BLE001 - one row's plays, never the replacement
            log.exception('Picture-in-picture channel %d: plays not refreshed after a replacement',
                          row_id)
    try:
        for provider_channel_id in sorted(feed_ids):
            output_feed.stop_feed_id(output_feed.feed_id_for_channel(provider_channel_id),
                                    output_feed.REASON_TAKEN_OFF)
        if feed_ids:
            output_feed.forget_answers()
    except Exception:                                   # noqa: BLE001 - never undoes the replacement
        log.exception('Output plays of replaced channels %s not ended after a replacement',
                      sorted(feed_ids))
    try:
        output_feed.relineup_logins(logins)
    except Exception:                                   # noqa: BLE001 - never undoes the replacement
        log.exception('IPTV output logins %s not handed their channel lists after a replacement',
                      sorted(logins))
    if epg:
        from .epg_scorecard import recheck_soon
        try:
            recheck_soon('a replacement carried EPG choices to another channel')
        except Exception:                               # noqa: BLE001 - never undoes the replacement
            log.exception('EPG findings recheck not queued after a replacement')


# ── The accept (section 10) ─────────────────────────────────────────────────────────────────

def _undo_link(old, new):
    """The live link that says `new` was replaced by `old` - replacing back is the undo."""
    return ChannelReplacement.query.filter_by(old_channel_id=new.id, new_channel_id=old.id).first()


def pairing_problem(old, new, *, picked, cfg, bounds=None):
    """Why `old` may not be replaced by `new` right now, or None. Re-derived from database ids
    on every accept: the server never trusts the client's claim that a pairing is a proposal.
    Returns (problem, match_kind)."""
    if old is None or new is None:
        return 'That channel no longer exists.', None
    if old.id == new.id:
        return 'A channel cannot replace itself.', None
    # Before the undo: B replaced by C cannot be undone back onto A (A by B), or C would stop
    # counting A's history with nothing said.
    first = ChannelReplacement.query.filter_by(old_channel_id=old.id).first()
    if first is not None:
        other = db.session.get(Channel, first.new_channel_id)
        return (f'"{old.name}" was already replaced by '
                f'"{other.name if other else "a deleted channel"}".'), None
    if _undo_link(old, new) is not None:
        return None, None
    if ChannelReplacement.query.filter_by(old_channel_id=new.id).first() is not None:
        return f'"{new.name}" has itself been replaced, so it cannot take another\'s place.', None
    if bounds is None:
        bounds = last_sync_bounds([old.account_id, new.account_id])
    missing = missing_channels_query(None, cfg, channel_ids=[old.id, new.id]).all()
    missing_ids = {c.id for c in missing}
    if not (channel_unlisted(old, bounds) or old.id in missing_ids):
        return f'"{old.name}" is still listed by its account\'s last sync.', None
    if channel_unlisted(new, bounds) or new.id in missing_ids:
        return f'"{new.name}" was not listed by its account\'s last sync either.', None
    kind = match_kind(old, new, _provider_of({old.account_id, new.account_id}))
    if kind is None:
        if not picked:
            return (f'"{new.name}" is not the same stream as "{old.name}"; pick it by hand '
                    'to replace it anyway.'), None
        kind = REPLACE_MATCH_PICKED
    return None, kind


def _write_link(old, new, kind, health, now):
    link = ChannelReplacement(
        old_channel_id=old.id, new_channel_id=new.id, accepted_at=now, match_kind=kind,
        health_carried=bool(health), old_name=old.name, old_account_name=_account_name(old))
    db.session.add(link)
    db.session.flush()
    return link


def _health_event(channel, before, after, on, link_id, old_name, why):
    from .health_recompute import _score_words
    detail = (f'Health score {"now counts" if on else "no longer counts"} the history of '
              f'"{old_name}" ({why}) - {_score_words(before, after)}')
    db.session.add(ChannelEvent(
        channel_id=channel.id, event_type=CHANNEL_HEALTH_HISTORY_CARRIED, detail=detail,
        extra_data=json.dumps({'carried': on, 'replacement_id': link_id,
                               'score_before': before, 'score_after': after})))


def _rescore(channel, cfg):
    """Replay `channel`'s score from its ledger as the link now stands. Returns (before,
    after). A channel with nothing to replay keeps no score, which is what a ledger with no
    observations means."""
    from .health_recompute import _rewrite_from_ledger, observation_ledger
    before = channel.health_score
    _rewrite_from_ledger(channel, observation_ledger(channel.id, cfg), cfg)
    return before, channel.health_score


def accept(old_id, new_id, options, *, cfg, surface=SURFACE_REVIEW, picked=False):
    """Replace one channel: one retry_on_locked unit with one commit - re-fetch both rows,
    check the pairing, replace(), the link row, the recompute - then the side effects after
    it. Raises ReplaceRefused with the sentence to show. Returns replace()'s result plus the
    link id and the new channel's score before and after.

    Replacing back (B by A after A by B) is the undo: the A-to-B link goes, B's score is
    replayed without A's history, and the swap and carry run the other way under the same
    rules, with no new link (section 5)."""
    options = set(options or ())

    @retry_on_locked()
    def _accept_and_commit():
        old = db.session.get(Channel, old_id)
        new = db.session.get(Channel, new_id)
        problem, kind = pairing_problem(old, new, picked=picked, cfg=cfg)
        if problem:
            raise ReplaceRefused(problem)
        undo = _undo_link(old, new)
        now = datetime.utcnow()
        if undo is not None:
            was_carried = undo.health_carried
            db.session.delete(undo)
            db.session.flush()
            result = replace(old, new, options - {CARRY_HEALTH}, surface, cfg=cfg)
            if was_carried:
                before, after = _rescore(old, cfg)
                _health_event(old, before, after, False, None, new.name,
                              'the replacement was undone')
            words = summary(result)
            for channel, other, role in ((old, new, 'old'), (new, old, 'new')):
                db.session.add(ChannelEvent(
                    channel_id=channel.id, event_type=CHANNEL_REPLACED,
                    detail=(f'Replacement undone: {_who(new)} is back in place of {_who(old)} '
                            f'- {words}'),
                    extra_data=json.dumps({'role': role, 'other_channel_id': other.id,
                                           'undo': True, 'surface': surface,
                                           'carried': result['carried']})))
            result.update(link_id=None, undo=True, score_before=new.health_score,
                          score_after=new.health_score)
            db.session.commit()
            return result
        health = CARRY_HEALTH in options
        link = _write_link(old, new, kind, health, now)
        # The score first: it reads only the link, and the events replace() writes then name
        # the health piece with the rest.
        before = after = new.health_score
        if health:
            before, after = _rescore(new, cfg)
            _health_event(new, before, after, True, link.id, old.name, 'it replaced that channel')
        from .health_recompute import observation_ledger
        has_history = bool(old.health_score_sample_count
                           or observation_ledger(old.id, cfg, through_links=False))
        state = (CARRIED if health else NOT_ASKED) if has_history else None
        result = replace(old, new, options, surface, cfg=cfg, link=link, health=state)
        link.carried = json.dumps(result['carried'])
        result.update(link_id=link.id, undo=False, match_kind=kind,
                      score_before=before, score_after=after)
        db.session.commit()
        return result

    result = _accept_and_commit()
    after_commit(result)
    log.info('Channel %d replaced by channel %d (%s): %s', old_id, new_id, surface,
             summary(result))
    return result


def accept_many(pairs, options, *, cfg, surface=SURFACE_REVIEW):
    """A bulk accept: a loop of accept() units, never one commit over many. `pairs` is
    [(old_id, new_id)]. Cut short, it is simply run again - an accepted channel is no longer
    stranded and is refused a second time. Returns (replaced results, [(old_id, reason)])."""
    done, skipped = [], []
    for old_id, new_id in pairs:
        try:
            done.append(accept(old_id, new_id, options, cfg=cfg, surface=surface))
        except ReplaceRefused as err:
            skipped.append((old_id, str(err)))
    return done, skipped


def set_health_carried(link_id, on, *, cfg):
    """Turn the link's health switch on or off from the new channel's page (section 6): the
    score is replayed with or without the old channel's history, and the move says so. Returns
    (before, after), or None when the switch did not move or the link is gone."""
    @retry_on_locked()
    def _switch_and_commit():
        link = db.session.get(ChannelReplacement, link_id)
        if link is None or bool(link.health_carried) == bool(on):
            return None
        link.health_carried = bool(on)
        db.session.flush()
        new = db.session.get(Channel, link.new_channel_id)
        before, after = _rescore(new, cfg)
        _health_event(new, before, after, bool(on), link.id, link.old_name, 'switched by hand')
        db.session.commit()
        return before, after

    return _switch_and_commit()


# ── The health chain (section 6) ────────────────────────────────────────────────────────────

def carried_chain(channel_id):
    """[(old channel id, cutoff, old name)] whose observations `channel_id`'s ledger counts:
    each live link into it with health_carried on, and theirs, down the chain, each cutoff the
    earliest accept on the way down. One query per hop; a cycle cannot form (replacing back
    removes the link) but is guarded anyway."""
    chain = []
    seen = {channel_id}
    frontier = [(channel_id, None)]
    while frontier:
        ids = [cid for cid, _ in frontier]
        cutoff_of = dict(frontier)
        links = ChannelReplacement.query.filter(
            ChannelReplacement.new_channel_id.in_(ids),
            ChannelReplacement.old_channel_id.isnot(None),
            ChannelReplacement.health_carried.is_(True)).all()
        frontier = []
        for link in links:
            if link.old_channel_id in seen:
                continue
            seen.add(link.old_channel_id)
            parent = cutoff_of[link.new_channel_id]
            cutoff = link.accepted_at if parent is None else min(parent, link.accepted_at)
            chain.append((link.old_channel_id, cutoff, link.old_name))
            frontier.append((link.old_channel_id, cutoff))
    return chain


# ── Deleting either row later (section 7) ───────────────────────────────────────────────────

def _move_history(old_id, new_id, cutoff, cfg):
    """Re-home the rows old_id's link was counting onto new_id: the observations at or before
    the cutoff (tests, the four health-observation events, finished recordings) and every
    exclusion. Read from old_id's own ledger, so exactly what the link counted moves."""
    from .database import ChannelEvent as CE
    from .health_recompute import (RECORDING_SOURCE_KINDS, SOURCE_TEST, observation_ledger)
    ledger = observation_ledger(old_id, cfg, through_links=False)
    tests, events, recordings, late = set(), set(), set(), []
    for o in ledger:
        if o.observed_at > cutoff:
            if o.kind in RECORDING_SOURCE_KINDS:
                late.append(o)
            continue
        if o.kind == SOURCE_TEST:
            tests.add(o.source_id)
        elif o.kind in RECORDING_SOURCE_KINDS:
            recordings.add(o.source_id)
        else:
            events.add(o.source_id)
    for chunk in chunked(sorted(tests), 500):
        ChannelTest.query.filter(ChannelTest.id.in_(chunk), ChannelTest.channel_id == old_id).update(
            {'channel_id': new_id}, synchronize_session=False)
    for chunk in chunked(sorted(events), 500):
        CE.query.filter(CE.id.in_(chunk), CE.channel_id == old_id).update(
            {'channel_id': new_id}, synchronize_session=False)
    for chunk in chunked(sorted(recordings), 500):
        Recording.query.filter(Recording.id.in_(chunk), Recording.channel_id == old_id,
                               Recording.status.notin_(CHANNEL_NEEDING_STATUSES)).update(
            {'channel_id': new_id,
             # provider-channel-write-ok: the recording's pointer follows its row
             'provider_channel_id': db.select(Channel.provider_channel_id)
             .where(Channel.id == new_id).scalar_subquery()}, synchronize_session=False)
    held = {(e.source_kind, e.source_id) for e in
            ChannelHealthExclusion.query.filter_by(channel_id=new_id).all()}
    for e in ChannelHealthExclusion.query.filter_by(channel_id=old_id).all():
        if (e.source_kind, e.source_id) in held:
            db.session.delete(e)   # the new channel already holds the same one
        else:
            e.channel_id = new_id
            held.add((e.source_kind, e.source_id))
    # A recording moves whole, but its post-process check can have landed after the accept,
    # which the link never counted. It stays not counted on the new channel, marked as such,
    # so the score is the same at the next recompute.
    now = datetime.utcnow()
    for o in late:
        if o.source_id in recordings and o.key not in held:
            db.session.add(ChannelHealthExclusion(
                channel_id=new_id, source_kind=o.kind, source_id=o.source_id,
                excluded_at=now, action=EXCLUDED_PAST_CUTOFF))
            held.add(o.key)
    return len(tests) + len(events) + len(recordings)


def before_channel_delete(channel_ids, cfg) -> int:
    """Clear or re-home every link that names one of `channel_ids`, which are about to be
    deleted, inside the delete's own unit and before detach_channel_references() and the bulk
    deletes (section 7). Both delete paths call it: the missing-channel delete and an account
    delete. Mutates without committing. Returns how many links it touched.

      * An old channel with a live link whose health is carried: what the link was counting
        moves to the new channel, so its score is unchanged at the next recompute, and
        old_channel_id goes NULL - the link stays as the record.
      * The same with the health not carried: nothing moves; old_channel_id goes NULL.
      * A new channel: its link rows go, and the old channel reads as unlisted again - unless
        the deleted channel was itself replaced (A by B, B by C, B deleted), when A's link is
        re-pointed to C with its own cutoff, counting A only where both links counted. When A
        goes in the same delete, A's history then moves to C like any old channel's.
    """
    ids = set(channel_ids)
    if not ids:
        return 0
    db.session.flush()
    touched = 0
    as_old, as_new = [], []
    for chunk in chunked(sorted(ids), 500):
        as_old += ChannelReplacement.query.filter(ChannelReplacement.old_channel_id.in_(chunk)).all()
        as_new += ChannelReplacement.query.filter(ChannelReplacement.new_channel_id.in_(chunk)).all()
    successor = {link.old_channel_id: link for link in as_old}
    gone = set()
    for link in as_new:
        # A by B, B by C, B deleted (and A too, perhaps): A's link now ends at the first channel
        # down the chain that survives, counting A only where every link on the way counted,
        # with A's own cutoff (always the earliest accept).
        carried, end, seen = bool(link.health_carried), link.new_channel_id, set()
        while end is not None and end in ids:
            seen.add(end)
            onward = successor.get(end)
            if onward is None or onward.new_channel_id in seen:
                end = None
                break
            carried = carried and bool(onward.health_carried)
            end = onward.new_channel_id
        if end is not None:
            link.health_carried = carried
            link.new_channel_id = end
        else:
            db.session.delete(link)
            gone.add(link.id)
        touched += 1
    for link in as_old:
        if link.id in gone:
            continue
        if link.new_channel_id not in ids and link.health_carried:
            _move_history(link.old_channel_id, link.new_channel_id, link.accepted_at, cfg)
        link.old_channel_id = None
        touched += 1
    db.session.flush()
    # An account delete removes channels through the ORM cascade, which would act on any
    # tests, events or exclusions it had already loaded for them; those moved.
    # Read by identity key, never `obj.id`: a chunked delete has already removed earlier
    # chunks' rows, and loading an expired one of those raises (dev/changelog/1943).
    for key, obj in list(db.session.identity_map.items()):
        if isinstance(obj, Channel) and key[1][0] in ids:
            db.session.expire(obj, ['tests', 'events', 'health_exclusions'])
    return touched


# ── The review (section 9) ──────────────────────────────────────────────────────────────────

#: What each carry checkbox brings over, for its tooltip on the review page and the Replace
#: confirm. Keyed like CARRY_LABELS, so a new piece is one entry in each.
CARRY_TIPS = {
    CARRY_HEALTH: ("The new channel's score counts the old channel's tests, recordings and IPTV "
                   "output plays up to now, so it does not start from nothing. You can turn this off later on the "
                   "new channel's page."),
    CARRY_GUIDE: ('When the old channel has a TV Guide row of its own, the new one takes it, in '
                  'the same place, and on the IPTV output too.'),
    CARRY_NOTES: 'The note on the old channel.',
    CARRY_ADJUSTMENT: "The plus or minus you set by hand on the old channel's score, with its note.",
    CARRY_PROFILE: 'The recording profile chosen for the old channel.',
    CARRY_PACE: 'Whether the old channel is read at its own pace when recording.',
    CARRY_TEST_SWITCH: ('The channel-wide switch that lets health checks test it. Only ever '
                        'turned on, never off.'),
    CARRY_HIDE: 'Hidden or always shown, when you set one by hand on the old channel.',
    CARRY_EPG: ("EPG ids you accepted or refused for the old channel, a guide source you picked for "
                "it, and a time offset you set on the same guide id, where the new channel's account reads that source."),
    CARRY_PIP: 'Picture-in-picture channels that show the old channel show the new one.',
    CARRY_SCHEDULED: ('Recordings scheduled on the old channel that have not started. A '
                      'recording already running is never moved.'),
}

#: A carry preview's states: what replace() would do with a piece if it were checked. The
#: page shows only the checked ones, so the preview never depends on the checkboxes.
PREVIEW_CARRY = 'carry'
PREVIEW_KEPT = 'kept'


def carry_facts(channel_ids) -> dict:
    """The per-channel facts a carry preview reads that are not columns on Channel, for many
    channels at once: {channel id: {'epg': bool, 'scheduled': int, 'pip': bool}}. A fixed
    number of queries per 400 channels, never one per row (CLAUDE.md, no hidden I/O in
    per-row loops)."""
    from .database import EpgChannelKey, EpgChannelOffset, PipChannel, ProviderChannel
    from .pip_channels import PIP_SOURCE_CHANNEL, ROLES
    from .provider_channels import of_rows
    ids = sorted(set(channel_ids))
    facts = {cid: {'epg': False, 'scheduled': 0, 'pip': False} for cid in ids}
    for chunk in chunked(ids, 400):
        # A guide answer is the provider channel's and is carried only from a stream's one
        # row (_carry_epg()), so that is what the preview offers.
        pcs = of_rows(chunk)
        streams = sorted(set(pcs.values()))
        rows_of = dict(db.session.query(Channel.provider_channel_id, db.func.count(Channel.id))
                       .filter(Channel.provider_channel_id.in_(streams))
                       .group_by(Channel.provider_channel_id)) if streams else {}
        answered = {pc for (pc,) in db.session.query(EpgChannelKey.provider_channel_id).distinct()
                    .filter(EpgChannelKey.provider_channel_id.in_(streams),
                            EpgChannelKey.status.in_([EPG_KEY_ACCEPTED, EPG_KEY_REJECTED]))}
        answered |= {pc for (pc,) in db.session.query(EpgChannelOffset.provider_channel_id)
                     .filter(EpgChannelOffset.provider_channel_id.in_(streams))}
        answered |= {pc for (pc,) in db.session.query(ProviderChannel.id).filter(
            ProviderChannel.id.in_(streams),
            ProviderChannel.epg_source_override_id.isnot(None))}
        for cid, pc in pcs.items():
            if pc in answered and rows_of.get(pc, 0) == 1:
                facts[cid]['epg'] = True
        for cid, n in (db.session.query(Recording.channel_id, db.func.count(Recording.id))
                       .filter(Recording.channel_id.in_(chunk),
                               Recording.status == REC_STATUS_SCHEDULED,
                               Recording.group_id.is_(None))
                       .group_by(Recording.channel_id)):
            facts[cid]['scheduled'] = n
        for role in ROLES:
            kind_col = getattr(PipChannel, f'{role}_kind')
            ref_col = getattr(PipChannel, f'{role}_ref')
            for (cid,) in (db.session.query(ref_col).distinct()
                           .filter(kind_col == PIP_SOURCE_CHANNEL, ref_col.in_(chunk))):
                if cid in facts:
                    facts[cid]['pip'] = True
    return facts


def carry_preview(old, new, facts) -> list:
    """[{'k', 'label', 'state'}] for every piece the old channel has something for: 'carry'
    when replace() would bring it over if checked, 'kept' when the new channel's own value
    stands (section 8: never overwritten). Mirrors replace()'s rules from columns and
    carry_facts(); the accept re-derives everything, so where the preview cannot know (an EPG
    source the new channel's account does not read) it says carry and the event says what
    happened."""
    of, nf = facts.get(old.id, {}), facts.get(new.id, {})
    out = []

    def piece(k, has, new_has, label=None):
        if has:
            out.append({'k': k, 'label': label or CARRY_LABELS[k],
                        'state': PREVIEW_KEPT if new_has else PREVIEW_CARRY})

    samples = old.health_score_sample_count or 0
    piece(CARRY_HEALTH, samples > 0, False,
          f'health history ({counted(samples, "observation")})')
    piece(CARRY_GUIDE, old.in_guide, new.in_guide)
    piece(CARRY_NOTES, bool(old.notes), bool(new.notes) and new.notes != old.notes)
    piece(CARRY_ADJUSTMENT, bool(old.manual_health_adjustment or old.manual_health_note),
          bool(new.manual_health_adjustment or new.manual_health_note))
    piece(CARRY_PROFILE, old.default_profile_id is not None, new.default_profile_id is not None)
    piece(CARRY_PACE, old.pace_realtime is not None, new.pace_realtime is not None)
    piece(CARRY_TEST_SWITCH, bool(old.test_enabled) and not new.test_enabled, False)
    piece(CARRY_HIDE, old.hidden_override is not None, new.hidden_override is not None)
    piece(CARRY_EPG, of.get('epg'), nf.get('epg'))
    piece(CARRY_PIP, of.get('pip'), False)
    n = of.get('scheduled', 0)
    piece(CARRY_SCHEDULED, n > 0, False, counted(n, 'scheduled recording'))
    return out


def stranded_count(bounds=None) -> int:
    """How many channels stranded_channels() would list: the number the menu
    and the Dashboard show while it is above zero."""
    return len(stranded_ids(bounds))


def _load_accounts(channels) -> None:
    """Every account of `channels` in one query, so reading `.account` on each one below is an
    identity-map hit rather than a query per row."""
    ids = sorted({c.account_id for c in channels if c.account_id is not None})
    for chunk in chunked(ids, 400):
        Account.query.filter(Account.id.in_(chunk)).all()


def group_stranded_view(group_id, bounds=None) -> dict:
    """What a group page says about its stranded members (section 9): {channel id: the
    account's name and last sync, when the channel was last listed, and each proposal's id,
    name and account}. A fixed number of queries whatever the group's size, and only the one
    that found nothing for a group whose members are all listed."""
    if bounds is None:
        bounds = last_sync_bounds()
    olds = stranded_channels(bounds, group_id=group_id)
    if not olds:
        return {}
    props = proposals(olds, bounds)
    _load_accounts(olds + [m for rows in props.values() for m, _ in rows])
    return {c.id: {
        'account': _account_name(c),
        # When the sync that found it unlisted finished: last_sync_bounds() is that same
        # sync, joined on this column, and the Replacements page names this time too.
        'account_synced': iso_or_none(c.account.last_sync_at) if c.account else None,
        'last_seen': iso_or_none(c.last_seen_at),
        'matches': [{'id': m.id, 'name': m.name, 'account': _account_name(m)}
                    for m, _ in props.get(c.id, [])],
    } for c in olds}


def guide_rows_view(channels, lifecycle, bounds=None) -> dict:
    """What the TV Guide says about its own channel rows (section 9): {channel id:
    {'unlisted': its account's last sync did not list it, 'matches': how many channels carry
    the same stream}} for each of `channels` that is unlisted or missing (`lifecycle`, from
    accounts.lifecycle_states_for_channels) and not already replaced - the channels the
    channel page offers Replace on. A fixed number of queries whatever the guide's size."""
    if bounds is None:
        bounds = last_sync_bounds()
    targets = [c for c in channels
               if channel_unlisted(c, bounds) or lifecycle.get(c.id, (None, None))[0] == 'missing']
    if not targets:
        return {}
    replaced = replaced_old_ids([c.id for c in targets])
    targets = [c for c in targets if c.id not in replaced]
    props = proposals(targets, bounds)
    return {c.id: {'unlisted': channel_unlisted(c, bounds), 'matches': len(props.get(c.id, []))}
            for c in targets}


def stranded_match_counts(bounds=None) -> dict:
    """{channel id: how many proposals} for every stranded channel: the groups list's badge
    counts its members against this (section 9). A fixed number of queries."""
    if bounds is None:
        bounds = last_sync_bounds()
    olds = stranded_channels(bounds)
    props = proposals(olds, bounds)
    return {c.id: len(props.get(c.id, [])) for c in olds}


def carried_labels(link) -> list:
    """The pieces a replacement brought over, in CARRY_PIECES order, from the link's record."""
    try:
        carried = json.loads(link.carried or '{}')
    except ValueError:
        log.warning('Replacement %d: unreadable carried record', link.id)
        return []
    return [CARRY_LABELS[p] for p in CARRY_PIECES if carried.get(p) == CARRIED]


def channel_page_view(channel, cfg, bounds=None) -> dict:
    """What a channel's page says about replacements (section 9), in a fixed handful of
    queries:

      * `replaced_by` - this channel is the old side of a live replacement;
      * `continues` - every replacement this channel is the new side of, live or with the
        old row since deleted, each with its health switch;
      * `chain` - carried_chain(), the old channels whose tests and recordings the page lists
        beside its own while their history counts;
      * `offer` - this channel is unlisted or missing and not replaced, with every proposal
        and its carry preview, for the Replace confirm."""
    from .database import ChannelReplacement as CR
    replaced_by = None
    link = CR.query.filter_by(old_channel_id=channel.id).first()
    if link is not None:
        new = db.session.get(Channel, link.new_channel_id)
        replaced_by = {'link_id': link.id, 'new': new, 'accepted_at': link.accepted_at,
                       'carried': carried_labels(link)}
    continues = []
    links = CR.query.filter_by(new_channel_id=channel.id).order_by(CR.accepted_at).all()
    alive = [lk.old_channel_id for lk in links if lk.old_channel_id]
    olds = {c.id: c for c in Channel.query.filter(Channel.id.in_(alive))} if alive else {}
    for lk in links:
        old = olds.get(lk.old_channel_id)
        continues.append({'link_id': lk.id, 'old': old, 'old_name': lk.old_name,
                          'old_account_name': lk.old_account_name,
                          'accepted_at': lk.accepted_at, 'health_carried': bool(lk.health_carried)})
    offer = None
    if replaced_by is None:
        if bounds is None:
            bounds = last_sync_bounds([channel.account_id])
        missing = missing_channels_query(None, cfg, channel_ids=[channel.id]).count()
        if channel_unlisted(channel, bounds) or missing:
            rows = proposals([channel]).get(channel.id, [])
            facts = carry_facts([channel.id] + [c.id for c, _ in rows])
            offer = {'matches': [{
                'id': c.id, 'name': c.name, 'account_id': c.account_id,
                'account': _account_name(c), 'kind': kind, 'score': c.health_score,
                'samples': c.health_score_sample_count or 0,
                'carry': carry_preview(channel, c, facts)} for c, kind in rows]}
    return {'replaced_by': replaced_by, 'continues': continues,
            'chain': carried_chain(channel.id), 'offer': offer}


def _channel_view(c):
    return {'id': c.id, 'name': c.name, 'account_id': c.account_id,
            'psid': c.provider_stream_id, 'last_seen': iso_or_none(c.last_seen_at),
            'score': c.health_score, 'samples': c.health_score_sample_count or 0,
            'in_guide': bool(c.in_guide)}


def review_payload() -> dict:
    """Everything the Replacements page draws, read in a fixed number of queries whatever the
    number of stranded channels (tests/test_scaling_pages.py): the stranded channels, every
    proposal for each with its carry preview, the groups each one is in, the accounts with
    their last sync and whether it shrank, and the choices for "Replace with channels from".

    One row per old channel, not per membership: a replacement is a fact about a channel and
    moves every group it is in (section 8.1), so a channel in two groups is one row with two
    group chips (dev/changelog/1789)."""
    from .database import Alert, Provider
    bounds = last_sync_bounds()
    olds = stranded_channels(bounds)
    props = proposals(olds, bounds)
    old_ids = [c.id for c in olds]
    cands = {cand.id: cand for rows in props.values() for cand, _ in rows}

    memberships, group_names = {}, {}
    for chunk in chunked(old_ids, 400):
        for cid, gid, gname in (db.session.query(ChannelGroupMember.channel_id,
                                                 ChannelGroup.id, ChannelGroup.name)
                                .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
                                .filter(ChannelGroupMember.channel_id.in_(chunk))):
            memberships.setdefault(cid, set()).add(gid)
            group_names[gid] = gname

    facts = carry_facts(old_ids + list(cands))
    account_ids = {c.account_id for c in olds} | {c.account_id for c in cands.values()}
    accounts = ({a.id: a for a in Account.query.filter(Account.id.in_(list(account_ids)))}
                if account_ids else {})
    provider_ids = {a.provider_id for a in accounts.values() if a.provider_id is not None}
    # Every account of a provider a stranded channel's account is on, so "Replace with
    # channels from" can name one that holds no proposal and say so in each row.
    peers = (Account.query.filter(Account.provider_id.in_(list(provider_ids)))
             .order_by(Account.name).all() if provider_ids else [])
    for a in peers:
        accounts.setdefault(a.id, a)
    providers = ({p.id: p.name for p in Provider.query.filter(Provider.id.in_(list(provider_ids)))}
                 if provider_ids else {})
    shrunk = set()
    if accounts:
        # duplicated from accounts.py::_raise_channel_lifecycle_alerts - the standing alert's
        # type and source key, which that module spells inline; rename them together.
        sources = {f'account:{aid}:feed-shrunk': aid for aid in accounts}
        for (source,) in (db.session.query(Alert.source)
                          .filter(Alert.alert_type == 'SYNC_FEED_SHRUNK',
                                  Alert.dismissed_at.is_(None),
                                  Alert.source.in_(list(sources)))):
            shrunk.add(sources[source])

    homes = {c.account_id for c in olds}
    # An account every stranded channel already lives on is what "own account" means;
    # offering it again would be one choice under two names (dev/changelog/1789).
    targets = [{'v': 'own', 'label': "Each channel's own account"}]
    targets += [{'v': str(a.id), 'label': f'{a.name} ({providers.get(a.provider_id, "")})'}
                for a in peers if homes != {a.id}]

    rows = [{
        'old_id': old.id,
        'groups': sorted(memberships.get(old.id, ()), key=lambda g: (group_names[g].lower(), g)),
        'matches': [{'id': cand.id, 'kind': kind, 'carry': carry_preview(old, cand, facts)}
                    for cand, kind in props.get(old.id, [])],
    } for old in olds]
    channels = {c.id: _channel_view(c) for c in olds}
    channels.update({c.id: _channel_view(c) for c in cands.values()})
    return {
        'rows': rows,
        'channels': channels,
        'groups': group_names,
        'accounts': {a.id: {'id': a.id, 'name': a.name, 'color': a.color,
                            'provider_id': a.provider_id,
                            'last_sync_at': iso_or_none(a.last_sync_at), 'shrunk': a.id in shrunk}
                     for a in accounts.values()},
        'targets': targets,
        'carry': carry_options(),
    }


def carry_options() -> list:
    """The carry checkboxes, in order, for the review page and the Replace confirm."""
    return [{'k': k, 'label': CARRY_LABELS[k][:1].upper() + CARRY_LABELS[k][1:],
             'tip': CARRY_TIPS[k]} for k in CARRY_PIECES]
