import json
import logging
import os
import threading
from datetime import datetime
from typing import NamedTuple
from urllib.parse import parse_qsl, urlencode

from flask import (Blueprint, render_template, request, redirect, url_for, flash, jsonify,
                   abort, current_app)
from werkzeug.datastructures import MultiDict

from ..json_numbers import is_whole, whole_number, whole_number_or_none
from .. import db
from ..database import (
    Account, Channel, ChannelGroup, ChannelGroupMember, EPGEntry, Recording,
    ChannelTest, ChannelEvent, ChannelHealthExclusion, OnDemandTestJob, Tag,
    RecordingProfile, HealthCheckProfile, detach_channel_references,

    CHANNEL_NEEDING_STATUSES, REC_STATUS_SCHEDULED, TEST_STATUS_CANCELLED, TEST_STATUS_COMPLETED,
)
from ..accounts import (
    account_listing_count, duplicate_groups_within, lifecycle_states_for_channels,
    NORM_DISABLED, resolve_normalization_mode, url_is_normalizable,
    missing_channels_query, next_sync_map,
)
from ..channel_groups import (clear_guide_listings_pins_on, drop_members_without_carrier,
                              group_channel_ids, memberships_of_channels_q,
                              report_orphaned_guide_groups)
from .. import (admission, recording_copies, channel_answers, channel_avoids, channel_hiding, check_owner, duplicate_streams, history_filter,
               long_jobs, pip_channels, provider_channels)
from ..config import load_config
from ..db_utils import chunked, in_ids, retry_on_locked
from ..logo_cache import resolve_logo_url, serve_logo
from ..long_jobs import long_job
from ..storage_dirs import manual_screenshot_paths
from .. import fmt_utils, test_sources
from ..fmt_utils import counted, plural
from ..health_score import set_manual_adjustment

log = logging.getLogger(__name__)

# Recording statuses that must block deleting the channel they reference outright -
# an in-flight capture/concatenation still needs the channel row. Any other recording
# instead gets channel_id set to NULL so it keeps its own name-only historical record
# (recordings.py already renders rec.channel is None as "Unknown channel" everywhere -
# this is a supported path, not new territory).
ACTIVE_RECORDING_STATUSES = CHANNEL_NEEDING_STATUSES

# Bulk SQL IN(...) chunk size for the missing-channel delete - keeps each statement well
# under any SQLITE_MAX_VARIABLE_NUMBER a deployment might be compiled with (this build
# tolerates far more, but the Docker/other-platform builds that public packaging will add
# may not).
_DELETE_CHUNK_SIZE = 500

# Ceiling on an explicitly-requested delete set (the detail page's single channel, the
# Browse tab's selection). The teardown itself chunks and would survive far more; this
# bounds what one request can make the server hydrate and partition, since unlike the
# account and group scopes the id list arrives from the client (dev/changelog/772).
_MAX_REQUESTED_DELETE_IDS = 5000

# The two /api/user-prefs keys the channel search owns. Named here rather than spelled at
# each use site because the route writes them into the page and the page writes them back:
# a typo in one of the two copies would silently store a preference nothing ever reads.
#
# THE `_v2` SUFFIX IS A RESET, and it is what a stored setup gets when the registry it
# describes changes incompatibly rather than just gaining a column. The page tolerates a
# stored key it no longer knows (it filters unknown keys and appends new ones), which is
# right for an ADDED column and wrong for this one: the Status column was deleted and the
# default set was rebuilt, so merging a stored setup forward would leave anyone who had
# ever opened the Columns popover on a set nobody chose - the old four minus Status, with
# Groups arriving switched off because the old `hidden` list said so (dev/changelog/860).
# The v1 rows are left in place, unread and harmless. Bump the suffix again only for
# another incompatible change; a new column never needs one.
CHANNEL_SEARCH_COLUMNS_PREF = 'channel_search_columns_v2'
CHANNEL_SEARCH_SAVED_PREF = 'channel_search_saved'
# Which card LINES the phone arrangement draws. Deliberately NOT the columns row: the
# desktop setup is an order plus a hidden set over table tracks, this is a visibility set
# over card lines, and one row would make each width overwrite the other's choice.
CHANNEL_SEARCH_CARD_FIELDS_PREF = 'channel_search_card_fields_v2'
# The AIRING grain's own two, and they are separate rows rather than a nested object
# inside the channel grain's for the same reason the card fields are separate from the
# columns: two grains legitimately want different setups, and one shared row would have
# each overwrite the other every time the grain toggle was flipped. Separate rows also
# mean a setup stored before the airing grain existed still loads unchanged.
CHANNEL_SEARCH_AIRING_COLUMNS_PREF = 'channel_search_airing_columns_v2'
CHANNEL_SEARCH_AIRING_CARD_FIELDS_PREF = 'channel_search_airing_card_fields_v2'
# Which version of the group-create flow's intro screen has been dismissed. A VERSION, not
# a boolean, so a release that changes what the screen says can bump the constant in
# static/js/group-create-flow.js and show it once more (dev/changelog/831). Spelled here
# and in that file, and the two must agree - the JS posts it back to this key.
GROUP_INTRO_SEEN_PREF = 'group_intro_seen_version'
from .channel_tests import _serialize_dup_groups, guide_check_note, schedule_phrase
from ..channel_tester import (get_status, health_check_profile_payload, health_check_signature,
                              testing_channel_ids)

channels_bp = Blueprint('channels', __name__)


def _guide_row_via(channel):
    """{'name', 'account', 'url'} of the row the TV Guide draws for `channel`'s guide row when
    that is another account's row of its stream, else None. One query at most."""
    from ..database import ProviderChannel
    if not channel.in_guide or not channel.provider_channel_id:
        return None
    pc = db.session.get(ProviderChannel, channel.provider_channel_id)
    if pc is None or not pc.lead_channel_id or pc.lead_channel_id == channel.id:
        return None
    lead = db.session.get(Channel, pc.lead_channel_id)
    if lead is None:
        return None
    return {'name': lead.name, 'account': lead.account.name,
            'url': url_for('channels.channel_detail', channel_id=lead.id)}


def _guide_conflicts(channel):
    """Other channels already in the guide that play the same address as this one while
    being a different provider channel: the one way two guide rows can still be one stream,
    since a guide row is its provider channel's and every account's row of a stream shares it
    (dev/changelog/2043). Any account's row of a guide channel may be the one on that
    address, so every row holding the guide row is asked, and each channel is named once, by
    the row that plays the address. One query."""
    if duplicate_streams.url_key(channel.stream_url) is None:
        return []
    query = Channel.query.filter(
        Channel.stream_url == channel.stream_url, Channel.id != channel.id,
        Channel.in_guide.is_(True))  # guide-flag-read-ok: any account's row of a channel that is its own guide row
    if channel.provider_channel_id is not None:
        query = query.filter(db.or_(Channel.provider_channel_id.is_(None),
                                    Channel.provider_channel_id != channel.provider_channel_id))
    return _one_per_channel(query.order_by(Channel.is_duplicate_loser.asc(), Channel.id.asc()).all())


def _one_per_channel(rows) -> list:
    """`rows` with one row kept per provider channel, the first given; a row the fold has
    not reached yet stands for itself. In id order."""
    seen, out = set(), []
    for row in rows:
        key = row.provider_channel_id if row.provider_channel_id is not None else ('row', row.id)
        if key not in seen:
            seen.add(key)
            out.append(row)
    return sorted(out, key=lambda r: r.id)


def _guide_duplicate_groups() -> list:
    """What Review Duplicates resolves: guide channels that play one address while being
    different provider channels, each group one row per channel (its lead carrier when that
    row is among them). Every row holding a guide row is read, since the address two
    channels share may be on a row that is not either one's lead; rows of ONE provider
    channel are one guide row and never a group by themselves. One query."""
    rows = (Channel.query.filter(Channel.in_guide.is_(True))  # guide-flag-read-ok: every account's row of a channel that is its own guide row
            .order_by(Channel.is_duplicate_loser.asc(), Channel.id.asc()).all())
    groups = []
    for group in duplicate_groups_within(rows):
        kept = _one_per_channel(sorted(group, key=lambda r: (bool(r.is_duplicate_loser), r.id)))
        if len(kept) > 1:
            groups.append(kept)
    return groups


def _conflict_names(conflicts) -> str:
    """The guide rows a channel clashes with, each with its account, for a sentence."""
    return fmt_utils.join_labels([f'{c.name} ({c.account.name})' for c in conflicts])


#: Batched per-channel lifecycle states (DESIGN-sync-resilience.md §5). Moved to
#: app/accounts.py beside channel_lifecycle_state itself when the channel search's row
#: payload became its third caller (dev/changelog/398); kept under the old local name so the
#: call sites below still read as they did.
_lifecycle_states_for_channels = lifecycle_states_for_channels



def _stream_url_view(channel, cfg) -> dict:
    """The Stream URL card (dev/changelog/1671): the URL the next stream on this channel would
    be launched with, masked for show and whole for Copy, the login and host it would use, and
    whether the playlist's own host or login is skipped - when it is, the playlist's URL is
    shown as not used. A fixed handful of queries.

    The shown URL is the Copy URL masked, so the two are always one URL. It used to be masked
    on the playlist's raw form and re-normalized under the current mode, which showed the
    playlist's host after a host swap, and a shape the stored URL may not have, beside a Copy
    that handed out the stored one (dev/docs/BUGS.md 2026-11-21). The raw-form path stays only
    as the fallback for a URL whose credentials mask_creds() cannot find in place."""
    from ..account_links import (host_of, next_stream, next_stream_url, playlist_rows_off,
                                 render_host, url_pair)
    from ..url_utils import mask_creds
    from .recordings import mask_creds_filter
    account = channel.account
    nxt = next_stream(account, cfg) if account is not None else None
    copy_url = next_stream_url(channel.stream_url, channel.account_id, nxt)
    shown = mask_creds(copy_url)
    if shown == copy_url and url_pair(copy_url) is not None:
        # Put on Copy's own host, never re-derived from the account's list, so the shown URL
        # and Copy cannot differ when a login brings its own hosts (dev/changelog/1778).
        masked = mask_creds_filter(channel.stream_url, channel.raw_stream_url, account)
        own = host_of(masked)
        shown = render_host(masked, frozenset([own]) if own else frozenset(), host_of(copy_url))
    off = playlist_rows_off([account.id]).get(account.id) if account is not None else None
    return {
        'shown': shown,
        'copy_url': copy_url,
        'next': nxt,
        'playlist_skipped': bool(off),
    }


def _unnormalizable_channel_ids(channels, cfg) -> set:
    """Ids of channels whose account has a normalization mode selected but whose URL has no
    user/password/id triplet to rebuild from, so normalization silently left it alone
    (changelog/258 Spec §2).

    Derived, never stored - it is a pure function of (url, mode) so it cannot go stale when
    either changes. The per-account mode is resolved once per account rather than per
    channel: resolve_normalization_mode() reads config when an account defers to the global
    default, which inside a row loop would be O(rows) disk I/O (CLAUDE.md "no hidden I/O in
    per-row loops").
    """
    mode_by_account: dict = {}
    out = set()
    for ch in channels:
        acct = ch.account
        if acct is None:
            continue
        if acct.id not in mode_by_account:
            mode_by_account[acct.id] = resolve_normalization_mode(acct, cfg)
        if mode_by_account[acct.id] == NORM_DISABLED:
            continue
        if not url_is_normalizable(ch.raw_stream_url or ch.stream_url or ''):
            out.add(ch.id)
    return out


def _parse_check_scope(raw):
    """Whether a missing-channel request is about the TV Guide's own check. A value this does not
    know is refused: read as no scope at all, it would widen the delete to every account."""
    if raw in (None, ''):
        return False
    if raw == 'guide':
        return True
    raise _BadRequestedIds('check must be "guide"')


def _missing_delete_candidates(account_id, cfg, group_id=None, channel_ids=None, guide_check=False):
    """(eligible, blocked_inuse, blocked_active) - the shared partitioning for both the
    missing-channel bulk-delete preview and the delete action itself, so the two can never
    disagree about which channels are actually eligible.

    blocked_inuse: in_guide, or holds any ChannelGroupMember row (either kind) - excluded
    from the batch entirely rather than warned-and-allowed, since silently dropping
    something visibly in the live guide or a group is the riskier of the two options the
    spec left open (dev/changelog/248).
    blocked_active: referenced by a non-terminal Recording - deleting the channel out from
    under an in-flight capture/concatenation must never happen. A recording that is only
    scheduled blocks too (dev/changelog/772), unless another account still lists the same
    provider channel: then the delete moves the recording to that row and says so on its
    timeline (dev/changelog/2146).

    `group_id` and `channel_ids` may combine: `group_id` scopes the candidate set to that
    group/health check's own channels and exempts THIS group's own membership rows from
    the "grouped" block, since by construction every candidate here is a member of it
    (membership in guide or in ANOTHER group still blocks, unchanged); `channel_ids`
    alongside it narrows that set further to an explicit subset - the group/health-check
    detail page's own selection-delete, scoped to just the channels selected there rather
    than the whole group. Without a `group_id`, `channel_ids` carries no such exemption -
    the single-channel delete on the channel detail page and the selection delete on the
    Browse tab (dev/changelog/772), neither of which has a "current group" to exempt, so a
    channel that is also in some group still blocks there. With neither, `account_id`
    applies (or no scope at all). `guide_check` scopes the set to what the TV Guide's own
    health check tests, for that check's page, and exempts nothing: a guide row blocks.

    Nothing about the request is trusted beyond the ids themselves: whether each one is
    actually missing from its provider's feed, and whether it is blocked, is re-derived
    here from the database on every call. An id that is neither eligible nor blocked is
    simply absent from all three lists - it is not missing (or no longer exists), which
    each caller reports rather than passing over in silence.
    """
    if group_id is not None:
        group = db.session.get(ChannelGroup, group_id)
        if group is None:
            return [], [], []
        scoped_ids = group_channel_ids(group)
        if channel_ids is not None:
            wanted = set(channel_ids)
            scoped_ids = [cid for cid in scoped_ids if cid in wanted]
        channel_ids = scoped_ids
        account_id = None
    elif guide_check:
        job = check_owner.guide_job()
        tested = {ch.id for ch in check_owner.target_lists(job)[0]} if job is not None else set()
        channel_ids = sorted(tested if channel_ids is None else tested & set(channel_ids))
        account_id = None
    elif channel_ids is not None:
        if not channel_ids:
            return [], [], []
        account_id = None

    candidates = missing_channels_query(account_id, cfg, channel_ids=channel_ids).all()
    if not candidates:
        return [], [], []

    candidate_ids = [ch.id for ch in candidates]
    # Only the row a member shows as is held back: another account's row of a grouped
    # stream may be deleted, and the member stays on the rows that remain
    # (drop_members_without_carrier()).
    grouped_ids_q = (
        db.session.query(ChannelGroupMember.channel_id)
        .filter(ChannelGroupMember.channel_id.in_(candidate_ids))
    )
    if group_id is not None:
        grouped_ids_q = grouped_ids_q.filter(ChannelGroupMember.group_id != group_id)
    grouped_ids = {r[0] for r in grouped_ids_q.all()}
    needing = db.session.query(Recording.channel_id, Recording.status).filter(
        Recording.channel_id.in_(candidate_ids),
        Recording.status.in_(ACTIVE_RECORDING_STATUSES)).all()
    # A recording still to start is of the provider channel and moves to another account's
    # row of it when this one is deleted (recording_copies.repoint_from_deleted()), so it
    # holds a row back only when no such row is left. One that has started holds the row it
    # is on (dev/changelog/2146).
    scheduled = {cid for cid, status in needing if status == REC_STATUS_SCHEDULED}
    movable = recording_copies.movable_rows(scheduled, cfg) if scheduled else set()
    active_rec_ids = {cid for cid, status in needing
                      if status != REC_STATUS_SCHEDULED or cid not in movable}

    blocked_inuse, blocked_active, eligible = [], [], []
    for ch in candidates:
        if ch.id in active_rec_ids:
            blocked_active.append(ch)
        elif ch.in_guide or ch.id in grouped_ids:
            blocked_inuse.append(ch)
        else:
            eligible.append(ch)
    return eligible, blocked_inuse, blocked_active


# ── Browse tab: the channel search ─────────────────────────────────────────────
#
# The page renders its own results from `/api/channels/search` - the engine, the URL
# contract and the response envelope are dev/docs/DESIGN-channel-search.md. Everything
# here is therefore page chrome that does NOT depend on the search: what the shell needs
# to paint before the first fetch answers, plus the bulk-action modals this tab has always
# shipped. Nothing in this route filters channels; adding a filter here would be a second
# place that answers "which of my channels", which is the thing the engine exists to stop.

def _saved_searches():
    """The saved-search list as stored, or [] - never an exception.

    One /api/user-prefs row holds the whole list. It is user-written JSON, so a value that
    is not the list of records this expects is treated as "nothing saved" rather than being
    allowed to 500 the page it is only decoration on.
    """
    from ..database import UserPref

    pref = db.session.get(UserPref, CHANNEL_SEARCH_SAVED_PREF)
    try:
        rows = json.loads(pref.value) if pref and pref.value else []
    except ValueError:
        log.warning('Saved channel searches are not valid JSON - ignoring them.')
        return []
    return rows if isinstance(rows, list) else []


#: Not part of a saved search: the page it was saved on and the errand it was opened for.
_SAVED_SEARCH_SKIP = frozenset({'page', 'add_to_group', 'replace_rec', 'rule', 'coll'})


def _default_saved_search_params():
    """The query string of the saved search marked default, or '' when there is none.

    Read HERE, and turned into a redirect, rather than applied by the page's JS: applying it
    client-side would leave the address bar and the screen disagreeing about what is being
    shown, so a link copied out of the bar would not reproduce it.

    The stored spelling is re-parsed through SearchState and re-serialized rather than
    trusted. It is user text in a JSON blob, and a saved search naming a filter dimension
    that has since been removed must not turn every bare visit to this page into a 400 -
    it says so in the log and the page opens unfiltered.
    """
    from ..channel_search import SearchState, SearchStateError

    for row in _saved_searches():
        if not isinstance(row, dict) or not row.get('is_default'):
            continue
        try:
            state = SearchState.from_params(
                MultiDict(parse_qsl(row.get('params') or '', keep_blank_values=True)))
        except SearchStateError as exc:
            log.warning('Default saved search %r is not usable, opening unfiltered: %s',
                        row.get('name'), exc)
            return ''
        # Built from to_params(), never by re-emitting the stored text: that function is the
        # URL contract, so a link into this search has exactly one speller. The page and the
        # errand a search was saved under are not part of it (dev/changelog/1913).
        return urlencode([(k, v) for k, v in state.to_params()
                          if k not in _SAVED_SEARCH_SKIP])
    return ''


def airing_search_url(query='', fields=None, replace_rec=None, **state_kwargs):
    """A link into the airing search, spelled ONCE.

    Every entry point into this search builds its URL from `SearchState.to_params()` rather
    than by hand-spelling parameter names in a template: the parameters are an API, so a
    renamed one is a breaking change to every link, and a link left unrepointed does not go
    red - it opens a search that quietly ignores what it was asked for
    (`DESIGN-channel-search.md` §2). Lives here because this module owns `channel_browser`,
    which is the page being linked to.
    """
    from ..channel_search import GRAIN_AIRINGS, SearchState

    if fields:
        state_kwargs['fields'] = tuple(fields)
    state = SearchState(q=query, grain=GRAIN_AIRINGS, replace_rec=replace_rec, **state_kwargs)
    params = urlencode(state.to_params())
    base = url_for('channels.channel_browser')
    return f'{base}?{params}' if params else base


def account_channels_url(account_id):
    """A link into Search Channels showing one account's channels, spelled once for
    airing_search_url's reason."""
    from ..channel_search import DimensionFilter, SearchState

    state = SearchState(filters=(DimensionFilter('acct', (str(account_id),), ()),))
    return f"{url_for('channels.channel_browser')}?{urlencode(state.to_params())}"


def _replace_rec_context():
    """The recording a `replace_rec=` visit came here to replace, or None.

    Resolved server-side so the strip can name the recording rather than showing a bare id,
    and so the page never has to trust a display name handed to it in a URL - the same rule
    `add_to_group` follows (DESIGN-channel-search.md 2.4).

    **An id that no longer resolves drops the context with a log line rather than erroring.**
    A stale link is expected here: the recording may have started, finished or been deleted
    between the link being copied and being followed, and a decoration may not 500 the page it
    decorates. Only a SCHEDULED recording is replaceable - replacing one that is already
    running would mean deleting a capture in progress.
    """
    rec_id = request.args.get('replace_rec', type=whole_number)
    if rec_id is None:
        return None
    rec = db.session.get(Recording, rec_id)
    if rec is None or rec.status != REC_STATUS_SCHEDULED:
        log.info('replace_rec=%s is not a scheduled recording any more - '
                 'opening the search without the replace context.', rec_id)
        return None
    return {'id': rec.id, 'name': rec.name}


def _event_labels():
    """{TheSportsDB event id: {'name', 'noun'}} for the `f.event` / `x.event` values in this
    visit's URL: what a league page's Search programs chip reads (dev/changelog/1539). From the
    database, never the URL; an id it does not hold is left out and the chip says so."""
    from ..database import SportsEvent, SportsLeague
    from ..sports_view import event_noun
    from ..sports_data import event_game_name
    # isdecimal: true only of what int() reads, where isdigit is also true of a superscript.
    ids = sorted({int(v) for k in ('f.event', 'x.event') for v in request.args.getlist(k)
                  if v.isdecimal() and whole_number_or_none(v) is not None})
    if not ids:
        return {}
    events = SportsEvent.query.filter(SportsEvent.tsdb_id.in_(ids)).all()
    leagues = {lg.id: lg for lg in SportsLeague.query.filter(
        SportsLeague.id.in_(sorted({e.league_id for e in events})))} if events else {}
    return {str(e.tsdb_id): {'name': event_game_name(e), 'noun': event_noun(leagues.get(e.league_id), e)}
            for e in events}


def _outcat_redirect():
    """Where an old `outcat=` address goes, None for a visit without one. `outcat` was the
    errand of making or editing an IPTV output category a search fills (dev/changelog/1869).
    Such a category is a channel collection put on the output now (dev/changelog/2262), so a
    category's id becomes its collection's `coll=` errand, and `outcat=new`, or a category
    that is gone, opens the same search with no errand."""
    from urllib.parse import urlencode
    from ..channel_search import RULE_CONTEXT_NEW, rule_context_value
    from ..database import OutputDynamicCategory
    if 'outcat' not in request.args:
        return None
    value = rule_context_value(request.args.get('outcat'))
    rest = [(k, v) for k, v in request.args.items(multi=True) if k not in ('outcat', 'coll')]
    if value is not None and value != RULE_CONTEXT_NEW:
        coll_id = db.session.query(OutputDynamicCategory.collection_id).filter_by(category_id=int(value)).scalar()
        if coll_id is not None:
            rest.append(('coll', str(coll_id)))
    return f'{request.path}?{urlencode(rest)}' if rest else request.path


def _cat_name_max() -> int:
    """The longest name + Category takes for a new category of the owner's own."""
    from ..output_arrangement import NAME_MAX
    return NAME_MAX


def _coll_name_max() -> int:
    from ..channel_collections import NAME_MAX
    return NAME_MAX


def _coll_context():
    """The channel collection errand a `coll=` visit came on (DESIGN-collections.md D18,
    dev/changelog/2260), resolved as `_rule_context()` resolves a rule: the collection's
    id, name, addresses, whether a search fills it already and whether it holds anything, or
    None for a collection that is gone."""
    from ..database import ChannelCollection, OutputDynamicMember
    value = request.args.get('coll', type=whole_number)
    if not value:
        return None
    coll = db.session.get(ChannelCollection, value)
    if coll is None:
        log.info('coll=%s is not a channel collection any more - opening the search without that '
                 'context.', value)
        return None
    held = (db.session.query(OutputDynamicMember.id)
            .filter(OutputDynamicMember.collection_id == coll.id).first() is not None)
    return {'id': coll.id, 'name': coll.name or '', 'has_search': bool(coll.search_params), 'empty': not held,
            'url': url_for('channel_collections.collection_page', collection_id=coll.id)}


def _catchange_labels():
    """{`f.catchange` value: {'name', 'gone'}} for this visit's URL: what the chip of a
    channel collection's history link says, from the database and never the URL
    (dev/changelog/1870). `gone` is how many of the line's channels no longer exist, which the
    count line says, since the search can only show the ones that do: a channel deleted since,
    and a channel group deleted since (channel_search._catchange_group_predicate, which never
    takes a group that was handed a deleted one's id for it). A line that was pruned is left
    out and the chip says so."""
    from ..channel_search import _catchange_group_predicate, catchange_parts
    from ..database import (Channel, ChannelCollection, ChannelGroup, OutputCategoryChange,
                            OutputCategoryChangeRow)
    from ..tz_utils import format_local
    from ..channel_collections import CHANGE_WORDS
    out = {}
    for value in sorted({v for k in ('f.catchange', 'x.catchange') for v in request.args.getlist(k)}):
        parts = catchange_parts(value)
        if parts is None:
            continue
        line = db.session.get(OutputCategoryChange, parts[0])
        if line is None:
            continue
        coll = db.session.get(ChannelCollection, line.collection_id)
        named = OutputCategoryChangeRow.query.filter_by(change_id=parts[0], kind=parts[1])
        total = named.count()
        groups_there = (db.session.query(db.func.count(ChannelGroup.id))
                        .filter(_catchange_group_predicate(value))
                        .scalar())
        there = (db.session.query(db.func.count(Channel.id))
                 .filter(Channel.id.in_(named.with_entities(OutputCategoryChangeRow.channel_id)
                                        .filter(OutputCategoryChangeRow.channel_id.isnot(None)).scalar_subquery()))
                 .scalar())
        out[value] = {'name': f"{coll.name if coll is not None else 'A channel collection'}: "
                              f"{CHANGE_WORDS.get(parts[1], parts[1]).lower()}, "
                              f"{format_local(line.at, 'datetime')}",
                      'gone': max(0, total - (groups_there or 0) - (there or 0)), 'total': total}
    return out


def _rule_context():
    """The auto-record rule errand a `rule=` visit came on (dev/changelog/1189), resolved:
    {'mode': 'new'}, {'mode': 'edit', 'id', 'name', 'url'}, or None.

    Resolved server-side for the same reasons as `_replace_rec_context()`: the bar names the
    rule from the database, never from the URL, and a rule deleted since the link was made
    drops the context with a log line rather than erroring."""
    from ..channel_search import RULE_CONTEXT_NEW, rule_context_value
    from ..database import AutoRule
    value = rule_context_value(request.args.get('rule'))
    if value is None:
        return None
    if value == RULE_CONTEXT_NEW:
        return {'mode': 'new', 'value': value}
    rule = db.session.get(AutoRule, int(value))
    if rule is None:
        log.info('rule=%s is not an auto-record rule any more - opening the search without '
                 'the rule context.', value)
        return None
    return {'mode': 'edit', 'value': value, 'id': rule.id, 'name': rule.name,
            'url': url_for('auto_rules.rule_page', rule_id=rule.id)}


def _channel_search_page_context():
    """Everything the search shell needs that is not part of the search itself.

    Deliberately small and search-independent: the row payload, the facet counts and the
    vocabularies all arrive over JSON, so nothing here may grow a per-row loop.
    """
    from ..database import UserPref
    from ..auto_rules import default_cap as auto_rule_default_cap
    from .auto_rules import verdict_phrases as auto_rule_phrases

    cfg = load_config()
    # Global, not account-scoped: this page has no account selected until the user picks
    # one as an ordinary filter, and the button names a whole-database cleanup.
    #
    # Hidden channels stay eligible for this sweep (hidden means out of the way, not
    # protected), so the header names how many of the batch the user cannot currently see
    # in the search - otherwise the button would offer to delete rows nobody is looking at
    # with no way to tell.
    #
    # Both numbers in one statement: a separate `hidden = 1` count made SQLite walk the
    # hidden index instead of the last_seen_at one, 57 ms on 262k channels against 0.2 ms
    # (dev/docs/BUGS.md 2026-12-06 @ 10:49:05 AM, dev/changelog/1903).
    missing_count, missing_hidden_count = missing_channels_query(None, cfg).with_entities(
        db.func.count(Channel.id),
        db.func.coalesce(db.func.sum(db.case((Channel.hidden.is_(True), 1), else_=0)), 0),
    ).one()

    # Review Duplicates is guide-scoped by design - it resolves channels already in the
    # guide that are one stream, which is a different question from the account-global
    # DUP badge a row carries. in_guide is true on a handful of rows, so this is cheap.
    # Two accounts' rows of one provider channel are one guide row and nothing to resolve
    # (dev/changelog/2043).
    dup_groups = _serialize_dup_groups(_guide_duplicate_groups(), cfg)

    health_check_profiles = HealthCheckProfile.query.order_by(HealthCheckProfile.name).all()
    check_profiles = health_check_profile_payload(
        cfg.get('channel_testing', {}), health_check_profiles)

    # Column setup and saved searches are server-side user config so they follow the user
    # across browsers (DESIGN.md 3.11) - the same generic /api/user-prefs rows the
    # recordings list already uses. Rendered into the first paint rather than fetched, so
    # the table is not laid out twice.
    col_pref = db.session.get(UserPref, CHANNEL_SEARCH_COLUMNS_PREF)
    card_pref = db.session.get(UserPref, CHANNEL_SEARCH_CARD_FIELDS_PREF)
    airing_col_pref = db.session.get(UserPref, CHANNEL_SEARCH_AIRING_COLUMNS_PREF)
    airing_card_pref = db.session.get(UserPref, CHANNEL_SEARCH_AIRING_CARD_FIELDS_PREF)

    def _pref(row):
        return json.loads(row.value) if row and row.value else None

    # The health-check modal's "Run at" radio only renders when the schedule macro is
    # handed a window_label, so omitting it here removed maintenance-window mode from
    # this entry point entirely rather than erroring (dev/docs/BUGS.md 2026-08-27).
    from ..check_window import format_window_label

    # Which version of the group-create flow's intro screen this user has dismissed, in
    # the same generic user-prefs store the column setup uses so it follows them between
    # browsers. Server-rendered rather than fetched: the flow decides on its first screen
    # before it opens, and a fetch would decide it after the modal was already up.
    intro_pref = db.session.get(UserPref, GROUP_INTRO_SEEN_PREF)

    return {
        # Zero accounts is the one reason an empty search is not the search's fault, so the
        # page says so above the box rather than leaving an empty list to explain itself.
        'has_accounts': db.session.query(Account.id).first() is not None,
        'window_label': format_window_label(cfg.get('channel_testing', {})),
        'group_intro_seen_version': _pref(intro_pref) or 0,
        'missing_count': missing_count,
        'missing_hidden_count': missing_hidden_count,
        'dup_groups': dup_groups,
        'check_profiles': check_profiles,
        'tester_status': get_status(),
        'col_prefs': _pref(col_pref),
        'card_field_prefs': _pref(card_pref),
        'airing_col_prefs': _pref(airing_col_pref),
        'airing_card_field_prefs': _pref(airing_card_pref),
        'saved_searches': _saved_searches(),
        'columns_pref_key': CHANNEL_SEARCH_COLUMNS_PREF,
        'card_fields_pref_key': CHANNEL_SEARCH_CARD_FIELDS_PREF,
        'airing_columns_pref_key': CHANNEL_SEARCH_AIRING_COLUMNS_PREF,
        'airing_card_fields_pref_key': CHANNEL_SEARCH_AIRING_CARD_FIELDS_PREF,
        'saved_pref_key': CHANNEL_SEARCH_SAVED_PREF,
        # The airing grain's Record button opens the shared record modal, which is
        # rendered by _record_modal.html and needs the profile list for its picker and
        # its padding maths. Four rows on this database - not a per-row cost.
        'profiles': RecordingProfile.query.order_by(RecordingProfile.name).all(),
        'replace_rec': _replace_rec_context(),
        'rule_ctx': _rule_context(),
        'coll_ctx': _coll_context(),
        'coll_name_max': _coll_name_max(),
        'cat_name_max': _cat_name_max(),
        'catchange_labels': _catchange_labels(),
        'event_labels': _event_labels(),
        # "Create rule from this search..." (static/js/auto-rule-modal.js): the cap a rule
        # without its own runs under, and the verdict wording its first-check toast uses.
        # The profile list it offers is the record modal's own picker, as Schedule
        # selected's is.
        'auto_rule_default_cap': auto_rule_default_cap(cfg),
        'auto_rule_phrases': auto_rule_phrases(),
    }


@channels_bp.route('/channels')
def channel_browser():
    # A BARE visit only: any parameter at all means the visitor stated a search of their
    # own, and a default that overrode that could not be got rid of. A bare URL therefore
    # means "no search stated" and gets the default - including after Clear all, which
    # leaves the address bar bare. The page names the saved search it is showing next to
    # the Saved button, so that is disclosed rather than mysterious.
    old = _outcat_redirect()
    if old is not None:
        return redirect(old)
    if not request.args:
        params = _default_saved_search_params()
        # Non-empty by construction, so the redirected request carries parameters and
        # cannot come back through here: no loop to guard against beyond this.
        if params:
            return redirect(f'{request.path}?{params}')
    return render_template('channels/search.html', **_channel_search_page_context())


# ── Health checks ──────────────────────────────────────────────────────────

@channels_bp.route('/channels/health-checks')
def channels_health_checks():
    """Every health check in one list, each row opening what owns it (DESIGN-collections.md 9,
    dev/changelog/2263). Nothing is made here."""
    from ..health_checks_view import page_context
    return render_template('channels/health_checks.html', **page_context(load_config()))


@channels_bp.route('/channels/health-checks/guide')
def channels_health_checks_guide():
    """The TV Guide's own health check (check_owner.GUIDE_PAGE): the page behind the guide's
    Health check tab, drawn by a channel group's template with no group behind it."""
    from .channel_groups import build_group_detail_context
    job = check_owner.guide_job()
    if job is None:
        return redirect(url_for('channels.channels_health_checks'))
    return render_template('channels/group_detail.html', **build_group_detail_context(None, job))


@channels_bp.route('/api/channels/health-checks/guide/rows')
def guide_check_rows_api():
    """Live refresh for that page's Channels table, in the shape a group's page reads
    (routes/channel_groups.py::detail_rows_answer())."""
    from .channel_groups import detail_rows_answer
    job = check_owner.guide_job()
    if job is None:
        return jsonify({'error': 'Job not found'}), 404
    return jsonify(detail_rows_answer(None, job))


# ── Old URL redirects (Health / Test Runs merged into Health Checks) ────────

@channels_bp.route('/channels/health')
def channels_health():
    """Old URL - the TV Guide check's page."""
    return redirect(url_for('channels.channels_health_checks_guide'))


@channels_bp.route('/channels/test-runs')
def channels_test_runs():
    """Old URL - moved to the consolidated Health Checks list."""
    return redirect(url_for('channels.channels_health_checks'))


@channels_bp.route('/channels/test-runs/<int:job_id>')
def test_run_detail(job_id):
    """Old URL - moved to the consolidated Health Checks list."""
    return redirect(url_for('channels.health_check_detail', job_id=job_id))


@channels_bp.route('/channels/health-checks/<int:job_id>')
def health_check_detail(job_id):
    """A health check IS its owner's page. The URL is kept for bookmarks, alert links
    and the Jobs page, and redirects to the page of what the check belongs to: a
    channel group, a channel collection or the TV Guide (check_owner.page()) - since every owner
    carries exactly one check there is nothing for a check-shaped URL to pin
    (dev/changelog/1077; the shared page itself is dev/changelog/273)."""
    job = db.session.get(OnDemandTestJob, job_id)
    page = check_owner.page(job) if job is not None else None
    if page is None:
        abort(404)
    return redirect(page)


# ── Channel detail (drill-down, not a tab) ──────────────────────────────────

CHANNEL_HEALTH_PAGE_SIZES = ('10', '25', '50', '100', 'all')


class _ListPagination:
    """Minimal page/pages/has_prev/has_next/prev_num/next_num shim for a plain Python
    list - mirrors the subset of flask_sqlalchemy.Pagination's public attributes
    the group page's Activity consumes, since Pagination itself isn't constructable
    outside .paginate()."""
    def __init__(self, page, per_page, total):
        self.page, self.per_page, self.total = page, per_page, total
        self.pages = max(1, -(-total // per_page)) if per_page else 1
        self.has_prev = page > 1
        self.has_next = page < self.pages
        self.prev_num = page - 1 if self.has_prev else None
        self.next_num = page + 1 if self.has_next else None


def _build_channel_timeline(channel_id):
    """Merge ChannelTest + Recording + ChannelEvent rows and IPTV output plays for one channel into a single
    chronological (newest-first) list of dicts, for the Activity Timeline section.

    Each entry carries `excluded`: True when the user has rolled the health score back past
    this observation (app/health_recompute.py), so the row can say it no longer counts. An
    excluded test still displays the "lifetime score after" it produced at the time, and
    that number no longer matches the channel's score - saying so is the point, since a row
    that silently disagrees with the score is the unexplainable number this app exists to
    avoid. One query for the whole set, not one per row.

    Its IPTV output plays are `play` entries, each the stretch of a play this channel served
    (output_feed_view.channel_plays()).

    Each of the channel's own observations carries `scope`, the words for whose fact it was
    (app/stream_outcome.py), and a fact about the stream that was observed on another
    account's copy is a `copy_observation` entry of its own: this channel's score counted it,
    so its timeline has to say where the number came from (dev/changelog/1883).
    """
    from ..health_recompute import (RECORDING_SOURCE_KINDS, observation_ledger,
                                    excluded_keys, SOURCE_CAPTURE_CORRECTION,
                                    SOURCE_FAILOVER, SOURCE_FAST_DELIVERY, SOURCE_PLACEHOLDER,
                                    SOURCE_PLAY, SOURCE_PLAY_CLEAN,
                                    SOURCE_RECORDING, SOURCE_STALL_DEMOTION, SOURCE_TEST)
    from ..database import (CHANNEL_FAILOVER_HEALTH_OBSERVATION,
                            CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION,
                            CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION,
                            CHANNEL_PLAY_HEALTH_OBSERVATION,
                            CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION,
                            CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION)

    from ..event_channels import game_words
    from ..output_feed_view import channel_plays
    from ..stream_outcome import SCOPE_SHORT, SCOPE_WORDS

    def scope_words(scope):
        # None for an observation stored before scopes existed, and for a row that is none.
        return {'short': SCOPE_SHORT[scope], 'long': SCOPE_WORDS[scope]} if scope in SCOPE_WORDS else None

    excluded = excluded_keys(channel_id)
    event_source_kind = {
        CHANNEL_FAILOVER_HEALTH_OBSERVATION: SOURCE_FAILOVER,
        CHANNEL_STALL_DEMOTION_HEALTH_OBSERVATION: SOURCE_STALL_DEMOTION,
        CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION: SOURCE_PLACEHOLDER,
        CHANNEL_FAST_DELIVERY_HEALTH_OBSERVATION: SOURCE_FAST_DELIVERY,
        CHANNEL_PLAY_HEALTH_OBSERVATION: SOURCE_PLAY,
        CHANNEL_PLAY_CLEAN_HEALTH_OBSERVATION: SOURCE_PLAY_CLEAN,
    }
    entries = []
    tests = ChannelTest.query.filter_by(channel_id=channel_id).all()
    outside_game = game_words(tests)
    ran_by = test_sources.sources(tests)
    for t in tests:
        entries.append({
            'kind': 'test', 'ts': t.test_started_at, 'obj': t, 'ran_by': ran_by[t.id],
            'outside_game': outside_game.get(t.id),
            'quality_breakdown': json.loads(t.quality_breakdown) if t.quality_breakdown else None,
            'blend_breakdown': json.loads(t.blend_breakdown) if t.blend_breakdown else None,
            'excluded': (SOURCE_TEST, t.id) in excluded,
            'scope': scope_words(t.scope),
        })
    for r in Recording.query.filter_by(channel_id=channel_id).all():
        entries.append({
            'kind': 'recording', 'ts': r.completed_at or r.start_time, 'obj': r,
            'quality_breakdown': json.loads(r.health_quality_breakdown) if r.health_quality_breakdown else None,
            'blend_breakdown': json.loads(r.health_blend_breakdown) if r.health_blend_breakdown else None,
            'correction_breakdown': json.loads(r.capture_quality_breakdown) if r.capture_quality_breakdown else None,
            'excluded': (SOURCE_RECORDING, r.id) in excluded,
            'correction_excluded': (SOURCE_CAPTURE_CORRECTION, r.id) in excluded,
            'scope': scope_words(json.loads(r.health_blend_breakdown).get('scope')
                                 if r.health_blend_breakdown else None),
        })
    for e in ChannelEvent.query.filter_by(channel_id=channel_id).all():
        extra = json.loads(e.extra_data) if e.extra_data else {}
        kind = event_source_kind.get(e.event_type)
        entries.append({'kind': 'channel_event', 'ts': e.timestamp, 'obj': e,
                         'blend_breakdown': extra.get('blend_breakdown'),
                         'excluded': kind is not None and (kind, e.id) in excluded,
                         'scope': scope_words(extra.get('scope')) if kind is not None else None})
    # What was said about the channel from another account's page of it, or written on the
    # row that leads it: its own guide row and a merge of answers are the channel's.
    for e, account in channel_answers.stream_wide_events(channel_id):
        entries.append({'kind': 'channel_event', 'ts': e.timestamp, 'obj': e,
                        'blend_breakdown': None, 'excluded': False, 'scope': None,
                        'via_account': account or 'another account'})
    cfg = load_config()
    # The stream's facts this channel's score read from its other copies.
    for o in observation_ledger(channel_id, cfg):
        if not o.from_copy:
            continue
        entries.append({
            'kind': 'copy_observation', 'ts': o.observed_at, 'obj': None, 'label': o.label,
            'copy_channel_id': o.channel_id, 'excluded': o.excluded,
            'bucket': ('tests' if o.kind == SOURCE_TEST
                       else 'recordings' if o.kind in RECORDING_SOURCE_KINDS else 'changes')})
    # The IPTV output plays it served, each its own stretch of the play (dev/changelog/2020).
    for ts, play in channel_plays(channel_id, cfg):
        entries.append({'kind': 'play', 'ts': ts, 'obj': None, 'play': play})
    entries.sort(key=lambda e: e['ts'], reverse=True)
    return entries


@channels_bp.app_template_filter('parse_json')
def parse_json_filter(raw):
    if not raw:
        return {}
    try:
        return json.loads(raw) or {}
    except Exception:
        return {}


def _health_checks_for_channel(channel):
    """Every health check whose run would test this channel, newest job first.

    Resolves membership per job rather than building the whole monitored-channel
    set (`channel_tester.monitored_channel_ids()`), because this page asks about
    exactly one channel: a group's is a membership lookup, and the TV Guide's own check is
    worked out (in_guide, minus test_enabled=False) and would otherwise load the entire guide. The
    disabled-member rule matches channel_groups.check_run_channels(): a run tests a
    member when both its membership's test_enabled and the channel-wide one are on. A
    channel collection's check is one more query
    (channel_collections.check_jobs_for_channel())."""
    membership_by_group = {m.group_id: m for m in channel.group_memberships}
    jobs = OnDemandTestJob.query.filter(OnDemandTestJob.group_id.isnot(None)).all()
    enrolled = []
    guide_job = check_owner.guide_job()
    if guide_job is not None and channel.in_guide and channel.test_enabled:
        enrolled.append(guide_job)
    for job in jobs:
        group = job.group
        if group is None:
            continue
        membership = membership_by_group.get(group.id)
        if membership is None:
            continue
        if not membership.test_enabled:
            continue
        enrolled.append(job)
    from ..channel_collections import check_jobs_for_channel
    enrolled += check_jobs_for_channel(channel)
    enrolled.sort(key=lambda j: j.id, reverse=True)
    return enrolled


#: The cards Customize this page arranges: Overview's, in the order a phone draws them (mockup
#: 102). A desktop reads the same order inside each column. A card on another tab always shows
#: there, whatever a layout saved when the page was one column hid (dev/changelog/2100).
CHANNEL_OVERVIEW_SECTIONS = ('health', 'whatson', 'games', 'inguide', 'setsum', 'recent')
CHANNEL_OVERVIEW_COLS = {'health': 'main', 'whatson': 'main', 'games': 'main',
                         'inguide': 'side', 'setsum': 'side', 'recent': 'side'}
CHANNEL_OVERVIEW_NAMES = {'health': 'Health and latest test', 'whatson': "What's on",
                          'games': 'Kept off games', 'inguide': 'In the guide and your merged channels',
                          'setsum': 'Settings', 'recent': 'Recent activity'}
CHANNEL_OVERVIEW_LAYOUT_PREF = 'channel_overview_layout'
#: The one-page layout Overview replaces, one for every device, and the Overview card each old
#: section became. Its order is not carried: the cards sit in two columns now.
_OLD_CHANNEL_LAYOUT_PREF = 'channel_detail_sections'
_OLD_CHANNEL_CARDS = {'health': 'health', 'games': 'games', 'whatson': 'whatson',
                      'settings': 'setsum', 'timeline': 'recent'}
#: How many entries Overview's Recent activity shows; History has them all.
RECENT_ACTIVITY_SHOWN = 5
#: Which view of the Settings tab a person last chose, Basic or Advanced.
CHANNEL_SETTINGS_VIEW_PREF = 'channel_detail_settings_view'
#: The channel page's tabs, each its own address (?tab=), in the strip's order (mockup 102).
CHANNEL_PAGE_TABS = ('overview', 'guide', 'history', 'accounts', 'settings')
#: The History tab's own parameters: each list's chip, how many rows it shows and its order.
_HISTORY_STATE = ('hist', 'shown', 'tsort', 'tdir', 'tests_shown', 'rsort', 'rdir', 'recs_shown')
#: A link into the channel's history opens the History tab, where those live; the old pages'
#: parameters too, so a link kept from before the lists showed more in place opens it.
_HISTORY_ARGS = _HISTORY_STATE + ('timeline_page', 'timeline_per_page', 'page', 'per_page')
#: How many rows a History list shows at first, and how many more each Show more adds.
HISTORY_STEP = 25


class _SortKey(NamedTuple):
    """One heading a History list sorts on (design/standard.md 4.11, 4.15): what it orders by,
    which way it starts, and the words for each way."""
    label: str
    expr: object
    start: int
    up: str
    down: str


def _history_url(channel_id, **changes) -> str:
    """This page's History tab with the lists as the address has them, `changes` made (None
    drops a parameter): what a chip, a Show more or a heading links to, so the other lists
    keep their place. A plain click asks util.js::bindHistoryChips, which takes the other lists'
    state from the address it is at by then."""
    args = {k: request.args.get(k) for k in _HISTORY_STATE if request.args.get(k)}
    args.update(changes)
    return url_for('channels.channel_detail', channel_id=channel_id, tab='history',
                   **{k: v for k, v in args.items() if v is not None})


def _history_list(channel_id, query, keys, sort_arg, dir_arg, shown_arg, tiebreak):
    """(rows, view) for one History list sorted on the server, so a sort covers every row and
    not only the ones on screen: newest first unless the address says otherwise, a missing
    value last whichever way, HISTORY_STEP rows and Show more for the next. `keys` is an
    ordered {key: _SortKey}, its first the default. Two queries, whatever the list holds."""
    default = next(iter(keys))
    k = request.args.get(sort_arg)
    if k not in keys:
        k = default
    way = {'asc': 1, 'desc': -1}.get(request.args.get(dir_arg), keys[k].start)
    shown = max(HISTORY_STEP, request.args.get(shown_arg, HISTORY_STEP, type=whole_number) or 0)
    total = query.order_by(None).count()
    expr = keys[k].expr
    rows = (query.order_by(None)
            .order_by(expr.is_(None), expr.asc() if way > 0 else expr.desc(), *tiebreak)
            .limit(shown).all())

    def order_args(key, d):
        if key == default and d == keys[default].start:
            return {sort_arg: None, dir_arg: None}
        return {sort_arg: key, dir_arg: 'asc' if d > 0 else 'desc'}

    heads = {key: {'on': key == k, 'dir': way if key == k else s.start,
                   'href': _history_url(channel_id, **order_args(key, -way if key == k else s.start))}
             for key, s in keys.items()}
    more = total - len(rows)
    return rows, {
        'total': total, 'more': more, 'step': HISTORY_STEP, 'k': k, 'dir': way, 'heads': heads,
        'more_href': _history_url(channel_id, **{shown_arg: len(rows) + HISTORY_STEP}) if more else None,
        'owns': [sort_arg, dir_arg, shown_arg],
        'keys': [{'k': key, 'label': s.label, 'start': s.start, 'up': s.up, 'down': s.down}
                 for key, s in keys.items()],
    }


def _test_sort_keys():
    """Test history's headings. Status sorts by how it went, a pass first one way and a failure
    first the other, the order its label is derived in (channel_tests._test_status_label)."""
    passed = db.and_(ChannelTest.status == TEST_STATUS_COMPLETED,
                     db.or_(ChannelTest.error_detail.is_(None), ChannelTest.error_detail == ''))
    rank = db.case((passed, 0), (ChannelTest.status == TEST_STATUS_COMPLETED, 1),
                   (ChannelTest.status == TEST_STATUS_CANCELLED, 2), else_=3)
    took = db.func.julianday(ChannelTest.test_ended_at) - db.func.julianday(ChannelTest.test_started_at)
    return {
        'tested': _SortKey('Tested', ChannelTest.test_started_at, -1, 'oldest first', 'newest first'),
        'status': _SortKey('Status', rank, -1, 'passes first', 'failures first'),
        'fps': _SortKey('FPS', ChannelTest.fps, -1, 'lowest first', 'highest first'),
        'frames': _SortKey('Frames received', ChannelTest.frame_pct, -1, 'fewest first', 'most first'),
        'bitrate': _SortKey('Bitrate', ChannelTest.bitrate_kbps, -1, 'lowest first', 'highest first'),
        'drops': _SortKey('Drops', ChannelTest.drop_count, -1, 'fewest first', 'most first'),
        'duration': _SortKey('Duration', took, -1, 'shortest first', 'longest first'),
        'score': _SortKey('Score', ChannelTest.quality_score, -1, 'lowest first', 'highest first'),
        'lifetime': _SortKey('Lifetime', ChannelTest.lifetime_score_after, -1, 'lowest first', 'highest first'),
    }


def _recording_sort_keys():
    """Recordings that scored it: its headings."""
    return {
        'completed': _SortKey('Completed', Recording.completed_at, -1, 'oldest first', 'newest first'),
        'name': _SortKey('Recording', Recording.name, 1, 'A to Z', 'Z to A'),
        'stalls': _SortKey('Stalls', Recording.total_stall_count, -1, 'fewest first', 'most first'),
        'restarts': _SortKey('Restarts', Recording.total_restart_count, -1, 'fewest first', 'most first'),
        'score': _SortKey('Score', Recording.health_quality_score, -1, 'lowest first', 'highest first'),
    }

def _carried_channel_overview():
    """The Overview a person starts on before they arrange it: the default order, with the cards
    they had hidden on the one-page layout hidden, or None when they never arranged that page."""
    from .recordings import read_section_pref
    old = read_section_pref(_OLD_CHANNEL_LAYOUT_PREF)
    if old is None:
        return None
    hidden = old.get('hidden') if isinstance(old.get('hidden'), list) else []
    gone = {_OLD_CHANNEL_CARDS[k] for k in hidden if k in _OLD_CHANNEL_CARDS}
    return {'order': list(CHANNEL_OVERVIEW_SECTIONS),
            'hidden': [s for s in CHANNEL_OVERVIEW_SECTIONS if s in gone]}


def channel_overview_layout() -> dict:
    """Overview's layout for Customize this page and its first paint (design/standard.md 4.4).
    Every card is named whether or not this channel draws it (Kept off games only while an answer
    stands), so a layout saved on one channel keeps its place for the card on another."""
    from ..section_layout import page_layout
    return page_layout(CHANNEL_OVERVIEW_LAYOUT_PREF, CHANNEL_OVERVIEW_SECTIONS, CHANNEL_OVERVIEW_COLS,
                       CHANNEL_OVERVIEW_NAMES, carried=_carried_channel_overview)


def _score_failing(score, cfg):
    """Whether a channel's score is in a band Settings counts as failing, the line the app draws
    everywhere else: a passed last test over such a score is not called Healthy."""
    from ..health_bands import band_for, band_is_failing, resolve_bands
    return score is not None and band_is_failing(band_for(score, resolve_bands(cfg)), cfg)


def _settings_view():
    """Basic or Advanced: the view of the Settings tab a person last chose."""
    from ..database import UserPref
    pref = db.session.get(UserPref, CHANNEL_SETTINGS_VIEW_PREF)
    return 'advanced' if pref is not None and pref.value == '"advanced"' else 'basic'


#: How many of a provider channel's carriers the channel page lists. One stream is one row
#: per account in the usual case, but a playlist can name one stream hundreds of times (a
#: divider line), and each of those is a row.
CARRIERS_SHOWN = 50


def _carriers_view(channel, cfg) -> dict:
    """The channel page's "Accounts that carry it" card: the provider channel this row
    is, and every account's row of it (DESIGN-provider-lineups.md 7.1, dev/changelog/2030).

    * `carried`: the stored answer to "does any subscription list this stream now"
      (ProviderChannel.carried). A row the fold has not reached yet was seen by a sync a
      moment ago and is carried.
    * `rows`: this row first, then the others by account and name, at most `CARRIERS_SHOWN`
      (`more` counts the rest). Each says its account, that account's name and category
      for the stream, whether its feed still lists it, whether it is hidden, the login and
      host its account's next stream would use, its own latest test, and `score`, the
      score that account's row has (the stream's facts and that account's own, with its
      adjustment).
    * `stream_score`: the stream's own score, from what any account has seen of the stream
      itself (ProviderChannel.health_score, dev/changelog/2042); None when nobody has.
    * `also`, `categories`: the other names and every category the carriers give it.

    * `lineup`: what a lineup names the channel ({name, logo_url, lineup, listings}), None
      when none does, and `in_lineup`: False for a channel no lineup lists on an owner that
      has an enabled one (DESIGN-provider-lineups.md 5.3), None where no lineup applies.

    A fixed number of queries plus one next-stream read per account, never one per row.
    """
    from .. import provider_lineups
    from ..account_links import next_stream
    from ..database import ProviderChannel
    from ..test_lookup import latest_tests_by_channel
    stream = (db.session.get(ProviderChannel, channel.provider_channel_id)
              if channel.provider_channel_id is not None else None)
    every = provider_channels.carriers(channel.provider_channel_id) or [channel]
    accounts = {a.id: a for a in Account.query.filter(
        Account.id.in_({c.account_id for c in every})).all()}

    def order(c):
        account = accounts.get(c.account_id)
        return (c.id != channel.id, (account.name if account else '').lower(),
                (c.name or '').lower(), c.id)

    every.sort(key=order)
    shown = every[:CARRIERS_SHOWN]
    lifecycle = lifecycle_states_for_channels(shown, cfg, accounts_by_id=accounts)
    tests = latest_tests_by_channel([c.id for c in shown], own_only=True)
    nexts = {aid: next_stream(account, cfg) for aid, account in accounts.items()}

    rows = []
    for c in shown:
        account = accounts.get(c.account_id)
        state, since = lifecycle.get(c.id, (None, None))
        rows.append({
            'id': c.id, 'name': c.name, 'category': c.category_name or '',
            'this': c.id == channel.id, 'lead': not c.is_duplicate_loser,
            'account': account, 'hidden': bool(c.hidden),
            'missing': state == 'missing', 'since': since,
            'next': nexts.get(c.account_id), 'test': tests.get(c.id),
            'score': (None if c.health_score is None else int(round(
                max(0, min(100, c.health_score + (c.manual_health_adjustment or 0)))))),
        })
    place = (provider_lineups.shown([channel.provider_channel_id])
             .get(channel.provider_channel_id))
    lineup = place if place and place['name'] else None
    own_name = ((lineup['name'] if lineup else channel.name) or '').casefold()
    also = list(dict.fromkeys(
        name for name in ([item['name'] for item in (place or {}).get('listings', ())]
                          + [c.name for c in every])
        if name and name.casefold() != own_name))
    in_lineup = (place is not None
                 if channel.account_id in provider_lineups.list_rules().lineup_account_ids
                 else None)
    return {
        'lineup': lineup,
        'in_lineup': in_lineup,
        'carried': bool(stream.carried) if stream is not None else True,
        'key': duplicate_streams.describe_key(channel) if len(every) > 1 else None,
        'rows': rows,
        'stream_score': (None if stream is None or stream.health_score is None
                         else int(round(stream.health_score))),
        'stream_observations': stream.health_score_sample_count if stream is not None else 0,
        'more': len(every) - len(shown),
        'total': len(every),
        'accounts': len(accounts),
        'also': also,
        'categories': list(dict.fromkeys(c.category_name for c in every if c.category_name)),
    }

# The "What's On" card is the TV Guide grid embedded as a single row, so it shares the
# guide's Layout machinery (app/routes/guide.py owns the defaults and the merge) but keeps
# its OWN pref keys. Two reasons, both deliberate: the card offers a strict SUBSET of the
# settings - it has no channel column, no sort and no channels to include or hide - and a
# control inside one channel's page must not silently reshape the whole TV Guide. Desktop
# and mobile split for the same reason the guide's do (DESIGN.md 12.3 as amended): a phone's
# field set must not reshape the desktop card.
WHATSON_LAYOUT_PREF_KEY = 'channel_detail_guide_layout_desktop'
WHATSON_LAYOUT_MOBILE_PREF_KEY = 'channel_detail_guide_layout_mobile'


def _quality_profile_stats(t):
    """Stream-quality stat cards for the Health card's grid (DESIGN-stream-quality-profile
    .md 4; dev/changelog/351). One flat list of {label, value, cls, tip}, appended to the
    existing Resolution/FPS/Frames/Bitrate/Drops/Audio cards - deliberately NOT a separate
    "Stream Profile" sub-section, since every one of these came out of the same test.

    Labels and tooltip wording come from app/fmt_utils.py, shared with the recording detail
    page and the group page's drawer.

    Returns [] when the test predates quality capture (all columns NULL), so the grid keeps
    its original six cards rather than gaining a row of dashes. Every card is emitted only
    for a value that is actually set, except the tri-state Scan/Frame rate pair, whose
    "Unknown" IS the measurement. Pure - no I/O, no queries.
    """
    if t is None or not t.video_codec:
        return []

    def stat(label, value, cls=None, tip=None):
        return {'label': label, 'value': value, 'cls': cls, 'tip': tip}

    stats = [stat('Codec', t.video_codec)]
    if t.bit_depth:
        stats.append(stat('Bit Depth', f'{t.bit_depth}-bit'))
    if t.chroma_subsampling:
        stats.append(stat('Chroma', fmt_utils.fmt_chroma(t.chroma_subsampling),
                          tip=fmt_utils.CHROMA_TIP))

    if t.interlaced is None:
        stats.append(stat('Scan', 'Unknown', tip=fmt_utils.SCAN_UNKNOWN_TIP))
    elif t.interlaced:
        stats.append(stat('Scan', 'Interlaced', cls='text-warning',
                          tip=fmt_utils.INTERLACED_TIP))
    else:
        stats.append(stat('Scan', 'Progressive', tip=fmt_utils.PROGRESSIVE_TIP))

    # The grid already carries an FPS card, so this one reports only the constant-vs-variable
    # verdict - repeating the number here would be two cards for one measurement.
    if t.is_vfr is None:
        stats.append(stat('Frame Rate', 'Unknown', tip=fmt_utils.VFR_UNKNOWN_TIP))
    elif t.is_vfr:
        stats.append(stat('Frame Rate', 'Variable', cls='text-warning', tip=fmt_utils.VFR_TIP))
    else:
        stats.append(stat('Frame Rate', 'Constant', tip=fmt_utils.CFR_TIP))

    if t.bits_per_pixel_frame:
        stats.append(stat(fmt_utils.EFFICIENCY_LABEL, f'{t.bits_per_pixel_frame:.4f}',
                          tip=fmt_utils.EFFICIENCY_TIP))
    # Gaps are the exception to "always show the card": a clean clip has zero, and a zero
    # card would read as a finding where there is none.
    if t.timeline_gap_count:
        stats.append(stat(
            'Timeline Gaps',
            f'{t.timeline_gap_count} ({(t.timeline_gap_seconds or 0):.1f}s)',
            cls='text-danger', tip=fmt_utils.TIMELINE_GAP_TIP))

    # Multi-track detection (dev/changelog/564) - only when there's genuinely more than
    # one track of a type; a normal single-video/single-audio test shows nothing here.
    if (t.video_track_count or 0) > 1 or (t.audio_track_count or 0) > 1:
        parts = []
        if (t.video_track_count or 0) > 1:
            parts.append(f'{t.video_track_count} video')
        if (t.audio_track_count or 0) > 1:
            parts.append(f'{t.audio_track_count} audio')
        tip = fmt_utils.TRACKS_TIP
        try:
            extra = json.loads(t.extra_tracks) if t.extra_tracks else []
        except ValueError:
            extra = []
        lines = []
        for tr in extra:
            bits = [tr.get('codec')]
            if tr.get('type') == 'audio' and tr.get('channels'):
                bits.append(f"{tr['channels']}ch")
            if tr.get('resolution'):
                bits.append(tr['resolution'])
            if tr.get('language'):
                bits.append(tr['language'])
            label = (tr.get('type') or '?').capitalize()
            lines.append(f"{label}: " + ' '.join(b for b in bits if b))
        if lines:
            tip = tip + '\n' + '\n'.join(lines)
        stats.append(stat('Tracks', ', '.join(parts), tip=tip))
    return stats


@channels_bp.route('/api/channels/<int:channel_id>/logo')
def channel_logo(channel_id):
    """Every channel logo a page shows: the cached copy, or the provider's fetched for this
    request, so a page never loads a provider's address itself (logo_cache.resolve_logo_url,
    dev/changelog/1901). Any channel in the catalog, since the search shows any. A logo that
    could not be had is a 404 the browser keeps for an hour, so a dead logo host is not asked
    again on every view while the page falls back to the channel's initials."""
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        abort(404)
    got = serve_logo(channel, load_config(), 'Web page')
    if isinstance(got, str):
        return jsonify({'error': got}), 404, {'Cache-Control': 'max-age=3600'}
    return got


def _test_carrier_names(tests, channel) -> dict:
    """{account_id: name} for the accounts, other than the channel's own, that the tests on
    the page were opened through (ChannelTest.carrier_account_id): an account whose login
    this channel's account streams on. One query for them all, none when there is none."""
    ids = {t.carrier_account_id for t in tests
           if t.carrier_account_id is not None and t.carrier_account_id != channel.account_id}
    if not ids:
        return {}
    return dict(db.session.query(Account.id, Account.name).filter(Account.id.in_(ids)).all())


@channels_bp.route('/api/channels/provider/<int:pc_id>/logo')
def provider_channel_logo(pc_id):
    """channel_logo() for a channel no account has a row for: the logo its lineup gives it,
    fetched for the request (logo_cache.serve_lineup_logo())."""
    from ..logo_cache import serve_lineup_logo
    got = serve_lineup_logo(pc_id, load_config(), 'Web page (lineup logo)')
    if isinstance(got, str):
        return jsonify({'error': got}), 404, {'Cache-Control': 'max-age=3600'}
    return got


#: The most upcoming listings and scheduled recordings the provider channel's page draws.
PROVIDER_CHANNEL_PAGE_ROWS = 50


def _provider_channel_or_row(provider_channel_id):
    """(the provider channel, the row it is shown as or None): the stored id followed
    through a merge, and the lead row of a channel some account has a row for."""
    from ..database import ProviderChannel
    from ..provider_channels import resolve
    pc = db.session.get(ProviderChannel, resolve(provider_channel_id) or 0)
    if pc is None:
        return None, None
    # Its lead carrier, the row every list shows it as; any row of it between a sync's
    # insert and the fold that names the lead.
    row = db.session.get(Channel, pc.lead_channel_id) if pc.lead_channel_id else None
    if row is None:
        row = (Channel.query.filter(Channel.provider_channel_id == pc.id)
               .order_by(Channel.is_duplicate_loser, Channel.id).first())
    return pc, row


@channels_bp.route('/channels/provider/<int:pc_id>')
def provider_channel_detail(pc_id):
    """The page of a channel no account has a row for (DESIGN-provider-lineups.md 4.2,
    dev/changelog/2048): what its lineups call it, why nothing opens it, its guide, its
    note, and what points at it. A channel an account has a row for has the channel page,
    and this address goes there. A fixed number of queries."""
    from .. import provider_lineups
    from ..database import (AutoRule, EpgSource, Provider, RuleMatch, RULE_MATCH_SCHEDULED)
    from ..logo_cache import provider_channel_logo_url
    pc, row = _provider_channel_or_row(pc_id)
    if pc is None:
        abort(404)
    if row is not None:
        return redirect(url_for('channels.channel_detail', channel_id=row.id))

    now = datetime.utcnow()
    listed = provider_lineups.shown([pc.id]).get(pc.id)
    named = listed if listed and listed['name'] else None
    # Listed only on hidden lines: no lineup names it, and the first such line is what the
    # search's "Show hidden channels" draws it under.
    hidden_as = None if named else provider_lineups.hidden_only([pc.id]).get(pc.id)
    name = (named or hidden_as or {}).get('name') or provider_lineups.UNNAMED_CHANNEL
    source_names = dict(db.session.query(EpgSource.id, EpgSource.name).all())
    guide_ids = [{'source': source_names.get(sid) or 'a source that is gone', 'guide_id': gid}
                 for sid, gid in provider_lineups.guide_keys([pc.id]).get(pc.id, ())]
    upcoming = (EPGEntry.query.filter(EPGEntry.provider_channel_id == pc.id,
                                      EPGEntry.stop_time > now)
                .order_by(EPGEntry.start_time).limit(PROVIDER_CHANNEL_PAGE_ROWS).all())
    groups = (db.session.query(ChannelGroup.id, ChannelGroup.name)
              .join(ChannelGroupMember, ChannelGroupMember.group_id == ChannelGroup.id)
              .filter(ChannelGroupMember.provider_channel_id == pc.id)
              .order_by(ChannelGroup.name, ChannelGroup.id).all())
    of_channel = db.and_(Recording.provider_channel_id == pc.id, Recording.group_id.is_(None))
    scheduled = (db.session.query(Recording.id, Recording.name, Recording.start_time)
                 .filter(of_channel, Recording.status == REC_STATUS_SCHEDULED)
                 .order_by(Recording.start_time).limit(PROVIDER_CHANNEL_PAGE_ROWS).all())
    rules = (db.session.query(AutoRule.id, AutoRule.name)
             .join(RuleMatch, RuleMatch.rule_id == AutoRule.id)
             .filter(RuleMatch.provider_channel_id == pc.id, RuleMatch.group_id.is_(None),
                     RuleMatch.action_taken == RULE_MATCH_SCHEDULED,
                     RuleMatch.program_start_time > now)
             .distinct().order_by(AutoRule.name, AutoRule.id).all())
    return render_template(
        'channels/provider_detail.html',
        pc=pc, name=name, named=named, hidden_as=hidden_as,
        initials=fmt_utils.initials(name),
        logo_url=provider_channel_logo_url(pc.id, pc.logo_url if named else None),
        provider=db.session.get(Provider, pc.provider_id) if pc.provider_id else None,
        listings=(hidden_as or listed or {}).get('listings', []),
        guide_ids=guide_ids,
        guide_source=source_names.get(pc.epg_source_id),
        upcoming=upcoming,
        upcoming_cap=PROVIDER_CHANNEL_PAGE_ROWS,
        groups=groups, scheduled=scheduled, rules=rules,
        past_recordings=(db.session.query(db.func.count(Recording.id))
                         .filter(of_channel, Recording.status != REC_STATUS_SCHEDULED)
                         .scalar() or 0),
        search_url=url_for('channels.channel_browser'),
    )


@channels_bp.route('/channels/provider/<int:pc_id>/notes', methods=['POST'])
@retry_on_locked()
def update_provider_channel_notes(pc_id):
    """The note of a channel no account has a row for, from its own page's form. One that
    has a row by now is written through that row, so every account's copy holds it."""
    pc, row = _provider_channel_or_row(pc_id)
    if pc is None:
        abort(404)
    notes = (request.form.get('notes') or '').strip() or None
    if row is not None:
        channel_answers.store(row, notes=notes)
    else:
        channel_answers.store_without_row(pc, notes=notes)
    db.session.commit()
    flash('Note saved.' if notes else 'Note cleared.', 'success')
    return redirect(url_for('channels.provider_channel_detail', pc_id=pc.id))


@channels_bp.route('/channels/<int:channel_id>')
def channel_detail(channel_id):
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        abort(404)
    # Read before the test rows: a result landing in between costs one extra refresh of
    # the live regions, where a signature read after them would vouch for a state the page
    # never showed (dev/changelog/1158).
    hc_sig = health_check_signature()['sig']

    # What Add to Guide asks about before it posts (channel-detail.js): the rows of this
    # stream already in the guide. One query, and none for a channel that is a row already.
    guide_conflicts = [] if channel.in_guide else [
        {'name': c.name, 'account': c.account.name} for c in _guide_conflicts(channel)]
    # A guide row is the provider channel's, drawn as its lead carrier (dev/changelog/2043):
    # on another account's copy "In Guide" is true, and the words name the row the guide
    # draws for it. One query, none when this row is the one drawn.
    guide_row_via = _guide_row_via(channel)

    # The guide is the provider channel's: every account's row of a stream counts the same.
    total_epg_count = (EPGEntry.query.filter(
        EPGEntry.provider_channel_id == channel.provider_channel_id).count()
        if channel.provider_channel_id is not None else 0)

    # Replacements (DESIGN-channel-successors.md section 9): a channel that took another's
    # place lists that channel's tests and recordings beside its own while its health
    # history counts, each up to the accept, so the score can be explained from the rows on
    # the page. A fixed handful of queries.
    from .. import channel_successors as successors
    cfg = load_config()
    succession = successors.channel_page_view(channel, cfg)
    own_or_inherited_test = db.or_(ChannelTest.channel_id == channel_id, *[
        db.and_(ChannelTest.channel_id == old_id, ChannelTest.test_started_at <= cutoff)
        for old_id, cutoff, _ in succession['chain']])
    inherited_names = {old_id: name for old_id, _, name in succession['chain']}

    # Test history is the channel's tests as every other page reads them (app/test_lookup.py):
    # its own, the inherited ones, and what a check found about the stream on another
    # account's copy, each of those named by the copy it ran on (dev/changelog/2103).
    from ..test_lookup import tests_of
    stream_tests, copy_ids = tests_of(channel_id)
    test_history, tests_view = _history_list(
        channel_id, ChannelTest.query.filter(db.or_(stream_tests, own_or_inherited_test)),
        _test_sort_keys(), 'tsort', 'tdir', 'tests_shown',
        (ChannelTest.test_started_at.desc(), ChannelTest.id.desc()))
    test_copies = {}
    if copy_ids:
        test_copies = {cid: {'name': name, 'account': account or '', 'account_id': account_id}
                       for cid, name, account, account_id in (
            db.session.query(Channel.id, Channel.name, Account.name, Channel.account_id)
            .outerjoin(Account, Account.id == Channel.account_id)
            .filter(Channel.id.in_(copy_ids)).all())}

    # The latest test as every other page reads it (app/test_lookup.py): the row's own, or
    # the stream-scoped test of another account's copy when a health check tested the stream
    # there. `latest_test_copy` names that copy so the page says whose test it is showing.
    from ..test_lookup import latest_tests_by_channel
    own_latest = latest_tests_by_channel([channel_id], own_only=True).get(channel_id)
    latest_test = latest_tests_by_channel([channel_id]).get(channel_id)
    latest_test_copy = None
    if latest_test is not None and latest_test.channel_id != channel_id:
        tested_on = db.session.get(Channel, latest_test.channel_id)
        if tested_on is not None:
            latest_test_copy = {
                'name': tested_on.name,
                'account': tested_on.account.name if tested_on.account else '',
                'url': url_for('channels.channel_detail', channel_id=tested_on.id)}

    # A test row is created with status='FAILED' as a placeholder and only updated to its
    # real terminal status when it finishes (channel_tester.py::_finalize_test) - so a test
    # actively running for THIS channel right now is indistinguishable from a really-failed
    # one by status alone. The tester module's live state is the only place that knows
    # "in progress", so the row currently being tested (always the newest - it's the row
    # this run just inserted) is named explicitly rather than falling into the FAILED
    # branch (CLAUDE.md "one flag, one meaning; states are enumerated").
    tester_status = get_status()
    in_progress_test_id = (
        own_latest.id
        if own_latest and tester_status['is_running']
           and channel_id in testing_channel_ids(tester_status)
        else None
    )

    # Both are pure formatting over rows already fetched above - no extra queries, so Show more
    # and a sort still cost the same queries at any size (test_scaling_pages).
    quality_stats = _quality_profile_stats(latest_test)
    test_ran_by = test_sources.sources(test_history)
    test_profiles = {t.id: fmt_utils.profile_summary(
        t.video_codec, t.bit_depth, t.chroma_subsampling, t.interlaced, t.is_vfr,
        resolution=t.resolution) for t in test_history}

    final_health_score = None
    if channel.health_score is not None:
        final_health_score = int(round(
            max(0, min(100, channel.health_score + channel.manual_health_adjustment))
        ))

    recording_observations, recordings_view = _history_list(
        channel_id,
        Recording.query.filter(
            db.or_(Recording.channel_id == channel_id, *[
                db.and_(Recording.channel_id == old_id, Recording.completed_at <= cutoff)
                for old_id, cutoff, _ in succession['chain']]),
            Recording.health_quality_score.isnot(None)),
        _recording_sort_keys(), 'rsort', 'rdir', 'recs_shown',
        (Recording.completed_at.desc(), Recording.id.desc()))

    # The timeline's filter chips (app/history_filter.py): filtered before it is cut short, so
    # a chip's count is the whole timeline's and Show more reaches into what the chip keeps. A
    # chip starts its list at HISTORY_STEP again.
    timeline_hist = history_filter.pick(request.args.get('hist'), history_filter.TIMELINE_FILTERS)
    every_timeline_entry = _build_channel_timeline(channel_id)
    timeline_chips, all_timeline_entries = history_filter.apply(
        every_timeline_entry,
        lambda e: e.get('bucket') or history_filter.TIMELINE_KIND_BUCKETS.get(e['kind']),
        history_filter.TIMELINE_FILTERS, timeline_hist,
        lambda key: _history_url(channel_id, hist=(key if key != history_filter.ALL else None),
                                 shown=None))
    timeline_shown = max(HISTORY_STEP, request.args.get('shown', HISTORY_STEP, type=whole_number) or 0)
    timeline_entries = all_timeline_entries[:timeline_shown]
    timeline_more = len(all_timeline_entries) - len(timeline_entries)
    timeline_view = {
        'more': timeline_more, 'step': HISTORY_STEP, 'owns': ['hist', 'shown'],
        'more_href': (_history_url(channel_id, shown=len(timeline_entries) + HISTORY_STEP)
                      if timeline_more else None)}

    recording_profiles = RecordingProfile.query.order_by(RecordingProfile.name).all()
    # "Create health check for this channel" opens the shared check-modal.js modal, which
    # needs the same profile readout the Browse tab's "Test selected" builds.
    health_check_profiles = HealthCheckProfile.query.order_by(HealthCheckProfile.name).all()

    # Every group this channel belongs to (badge links in the header). Single-channel
    # page: one relationship load, group joined-eager per membership.
    channel_kind_groups = [gm.group for gm in channel.group_memberships]
    # The subset whose own guide row carries this channel's listings. "In the guide
    # directly" and "in the guide via FS1" are two separate facts and the page states both
    # (dev/changelog/759); reading Channel.in_guide alone can only answer the first, and
    # answering only the first is what let this page tell a grouped channel it was not in
    # the TV Guide at all. Free - the group rows are already loaded above.
    guide_via_groups = [g for g in channel_kind_groups if g.in_guide]
    # The hide/un-hide sentence, built in one place so the header, the kebab and the sticky
    # bar cannot word the same state three ways. Free: `in_group` comes off the membership
    # rows already loaded on the line above, not a query of its own.
    # Groups and health checks are two distinct things, so the header shows two chip
    # kinds rather than one "memberships" pile (dev/changelog/323).
    health_checks = _health_checks_for_channel(channel)
    # The guide-check switch on the Settings tab flips Channel.test_enabled
    # through the system job's own toggle route, so the page needs that job's id whenever
    # the channel is in the guide (enrolled or not - turning it back on needs it too).
    system_job = check_owner.guide_job()
    guide_check_job_id = system_job.id if (system_job is not None and channel.in_guide) else None

    # The answers keeping it off games, and a -100 or a hide set from the stop-using dialog
    # (dev/changelog/1889). None when nothing stands, and then the card is not drawn.
    from ..tz_utils import get_display_tz, is_24h
    kept_off = channel_avoids.channel_card(channel, get_display_tz(), is_24h())

    lifecycle_by_channel = _lifecycle_states_for_channels([channel], cfg)
    # Which check will test it next and when, for a channel no test has reached yet - so
    # "never tested" on a channel that is enrolled says what happens next rather than
    # reading as a contradiction of its own Testing chip (dev/changelog/1271).
    ct_cfg = cfg.get('channel_testing', {})
    next_check = None
    for job in health_checks:
        phrase = schedule_phrase(job, ct_cfg)
        if phrase:
            next_check = (job, phrase)
            break
    # Add to Guide also enrolls the channel in the guide's own check; its tooltip says so.
    add_guide_note = (guide_check_note(system_job, ct_cfg)
                      if not channel.in_guide and channel.test_enabled else None)

    # The Health card's "Latest screenshot" tile shows a hand capture while it is newer than
    # the latest test (dev/changelog/1160). No stat of the file: the column is the record.
    manual_shot = None
    if channel.screenshot_captured_at and (
            latest_test is None
            or channel.screenshot_captured_at >= latest_test.test_started_at):
        from ..storage_dirs import manual_screenshot_path
        manual_shot = {
            'at': channel.screenshot_captured_at,
            'url': url_for('channel_tests.serve_screenshot',
                           filename=os.path.basename(manual_screenshot_path(cfg, channel.id)),
                           v=int(channel.screenshot_captured_at.timestamp())),
        }

    lifecycle_state, lifecycle_since = lifecycle_by_channel.get(channel.id, (None, None))

    # What's On is the guide grid with one row in it, so it takes the guide's own window,
    # tag list and Layout state (under this page's keys - see the constants above). Both
    # breakpoints' dicts are rendered because which one applies is a media query the server
    # cannot see. All four reads are per-request, never per row.
    from .guide import read_guide_layout, guide_tags
    guide_window_days = max(1, int(cfg.get('sync', {}).get('epg_days_ahead', 3) or 3))
    tags = Tag.query.order_by(Tag.name).all()
    whatson_layout = read_guide_layout(cfg, WHATSON_LAYOUT_PREF_KEY)
    whatson_layout_mobile = read_guide_layout(cfg, WHATSON_LAYOUT_MOBILE_PREF_KEY, mobile=True)

    from ..check_window import format_window_label
    window_label = format_window_label(cfg.get('channel_testing', {}))

    # "Search all EPG data" on the What's On card: every future airing on THIS channel,
    # not just what the guide row above happens to render. The `chan` dimension is
    # normally reached only from the search box's suggestion menu ("This exact
    # channel") - this is its second entry point.
    from ..channel_search import DimensionFilter
    chan_epg_search_url = airing_search_url(
        filters=(DimensionFilter('chan', (str(channel.id),), ()),))
    # The What's On card's program chooser: "where else is THIS program on", so program
    # titles only (the recording page's Find another airing asks the same question).
    program_airings_url = airing_search_url(fields=('epg-title',))

    # How many step-backs are available and what the next one would leave the score at -
    # both promised in the confirm dialogs, so both come from the same replay that will run
    # (app/health_recompute.py). A fixed handful of queries, none of them per row.
    from ..channel_groups import RANKED_BY_RECORD, effective_score, ranked_by
    from ..event_channels import checks_left_out, game_words, record_of, record_words
    from ..health_recompute import excluded_keys, rollback_preview, SOURCE_TEST
    health_rollback = rollback_preview(channel, cfg)
    # Test History marks a rolled-back test the way the Activity Timeline does, or a test
    # that no longer counts reads exactly like one that does. One query for the whole set.
    excluded_test_ids = {sid for kind, sid in excluded_keys(channel.id) if kind == SOURCE_TEST}

    # Where this channel's guide comes from and why (DESIGN-epg-sources.md §9.3). A fixed
    # handful of queries whatever the number of sources.
    from ..epg_sources import case_sensitive_matching, channel_guide_view
    guide_source = channel_guide_view(channel, case_sensitive_matching(cfg))
    # `epg_gap` costs no query of its own: total_epg_count is already fetched above, and the
    # hide purge deletes ALL of a channel's entries, so zero of them on a visible channel
    # with a key into a source it reads is exactly the un-hidden-with-a-stale-guide case.
    # A key, never the tvg-id: a key the user set fills in as well, and a provider id the
    # user stopped using does not (dev/changelog/1716).
    hide = channel_hiding.hide_state(
        channel, in_group=bool(channel_kind_groups),
        epg_gap=(not channel.hidden and guide_source['keyed'] and total_epg_count == 0))

    # What it ranks by with no score of its own: its category's record, in words, or None.
    ranks_by = None
    if ranked_by(channel) == RANKED_BY_RECORD:
        ranks_by = {'words': record_words(record_of(channel.account_id, channel.category_name)),
                    'rank': effective_score(channel), 'adjusted': bool(channel.manual_health_adjustment)}

    carriers = _carriers_view(channel, cfg)
    tab = request.args.get('tab')
    if tab not in CHANNEL_PAGE_TABS:
        tab = 'history' if any(k in request.args for k in _HISTORY_ARGS) else 'overview'
    # The Guide reaches big number: the last listing across every source that continues the
    # guide, short enough for a big number ("Dec 24", "Tomorrow") and in full in its tooltip.
    guide_reach = None
    if guide_source['chain']:
        from ..tz_utils import date_label, short_date_label, to_local
        tz, now = get_display_tz(), datetime.utcnow()
        last_day = to_local(max(c['until'] for c in guide_source['chain']), tz).date()
        guide_reach = {'day': short_date_label(last_day, now, tz),
                       'full': date_label(last_day, now, tz),
                       'source': guide_source['chain'][0]['name']}
    shown_name = carriers['lineup']['name'] if carriers['lineup'] else channel.name
    return render_template('channels/detail.html',
        channel=channel,
        tab=tab,
        guide_reach=guide_reach,
        head_initials=fmt_utils.initials(shown_name),
        next_sync_at=(next_sync_map([channel.account])[channel.account_id]
                      if channel.account is not None else None),
        logo_url=resolve_logo_url(channel, (carriers['lineup'] or {}).get('logo_url')),
        window_label=window_label,
        channel_kind_groups=channel_kind_groups,
        guide_via_groups=guide_via_groups,
        next_check=next_check,
        add_guide_note=add_guide_note,
        hide=hide,
        health_checks=health_checks,
        lifecycle_state=lifecycle_state,
        not_normalizable=channel.id in _unnormalizable_channel_ids([channel], cfg),
        lifecycle_since=lifecycle_since,
        succession=succession,
        inherited_names=inherited_names,
        replace_payload=_replace_payload(channel, succession),
        carriers=carriers,
        guide_conflicts=guide_conflicts,
        guide_row_via=guide_row_via,
        stream_view=_stream_url_view(channel, cfg),
        kept_off=kept_off,
        total_epg_count=total_epg_count,
        guide_source=guide_source,
        chan_epg_search_url=chan_epg_search_url,
        program_airings_url=program_airings_url,
        test_history=test_history,
        tests_view=tests_view,
        test_copies=test_copies,
        test_carriers=_test_carrier_names(test_history, channel),
        latest_test=latest_test,
        latest_test_copy=latest_test_copy,
        manual_shot=manual_shot,
        in_progress_test_id=in_progress_test_id,
        in_progress_test_ids=[in_progress_test_id] if in_progress_test_id else [],
        hc_sig=hc_sig,
        quality_stats=quality_stats,
        test_profiles=test_profiles,
        test_ran_by=test_ran_by,
        coded_tip=fmt_utils.CODED_TIP,
        final_health_score=final_health_score,
        health_rollback=health_rollback,
        excluded_test_ids=excluded_test_ids,
        outside_game_words=game_words(test_history),
        ranks_by=ranks_by,
        checks_left_out=checks_left_out(channel.id) if final_health_score is None else 0,
        pace_realtime_default=bool(cfg.get('ffmpeg', {}).get('pace_realtime', False)),
        recording_observations=recording_observations,
        recordings_view=recordings_view,
        timeline_entries=timeline_entries,
        timeline_total=timeline_chips[0]['count'],
        timeline_chips=timeline_chips,
        timeline_view=timeline_view,
        recording_profiles=recording_profiles,
        check_profiles=health_check_profile_payload(
            cfg.get('channel_testing', {}), health_check_profiles),
        tester_status=tester_status,
        guide_check_job_id=guide_check_job_id,
        layout=channel_overview_layout(),
        recent_entries=every_timeline_entry[:RECENT_ACTIVITY_SHOWN],
        score_failing=_score_failing(final_health_score, cfg),
        settings_view=_settings_view(),
        profiles=recording_profiles,  # _record_modal.html + GUIDE_CONFIG.profiles expect this name
        guide_tags=guide_tags(tags),
        guide_window_days=guide_window_days,
        whatson_layout=whatson_layout,
        whatson_layout_pref_key=WHATSON_LAYOUT_PREF_KEY,
        whatson_layout_mobile=whatson_layout_mobile,
        whatson_layout_mobile_pref_key=WHATSON_LAYOUT_MOBILE_PREF_KEY,
    )


@channels_bp.route('/channels/<int:channel_id>/toggle', methods=['POST'])
@retry_on_locked()
def toggle_channel(channel_id):
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        flash('Channel not found.', 'error')
        return redirect(url_for('channels.channel_browser'))

    next_url = request.form.get('next') or request.referrer or url_for('channels.channel_browser')

    # Group membership is not consulted: this toggles THIS channel's own row, and a member
    # is free to hold one alongside its group's (dev/changelog/751). The route used to
    # refuse outright for any member and flash "add the group on the Groups tab instead".
    if channel.in_guide:
        # The row is the provider channel's: it goes from every account's row of the stream.
        channel_answers.take_guide_row(channel)
        flash(f'"{channel.name}" removed from guide.', 'success')
        db.session.commit()
        return redirect(next_url)

    confirmed = request.form.get('confirm') == '1'
    if not confirmed:
        # The page asks first (channel-detail.js, with `confirm`), so this is the answer for a
        # copy that reached the guide after the page loaded. It used to redirect with query
        # parameters nothing read, so the click did nothing and said nothing.
        conflicts = _guide_conflicts(channel)
        if conflicts:
            flash(f'"{channel.name}" was not added to the guide: it is the same stream as '
                  f'{_conflict_names(conflicts)}, already in your guide. Click Add to Guide '
                  'again to add it anyway.', 'warning')
            return redirect(next_url)

    from .guide import give_own_guide_row
    give_own_guide_row(channel)
    note = (guide_check_note(check_owner.guide_job())
            if channel.test_enabled else None)
    flash(f'"{channel.name}" added to guide.' + (f' {note}' if note else ''), 'success')
    db.session.commit()
    return redirect(next_url)


def _replace_payload(channel, succession):
    """What channel-detail.js needs for the Replace confirm and the Count its history switch
    (DESIGN-channel-successors.md section 9): the proposals with their carry previews, the
    carry checkboxes, and this channel's own score. Built from rows already loaded."""
    from .. import channel_successors as successors
    offer = succession['offer']
    return {
        'matches': offer['matches'] if offer else [],
        'carry': successors.carry_options(),
        'score': channel.health_score,
        'samples': channel.health_score_sample_count or 0,
        'groups': [gm.group.name for gm in channel.group_memberships],
        'inGuide': bool(channel.in_guide),
    }


@channels_bp.route('/channels/<int:channel_id>/repoint', methods=['POST'])
def repoint_channel(channel_id):
    """Re-point a missing channel onto a surviving channel with the same stream URL: a
    replacement (channel_successors.accept(), dev/docs/DESIGN-channel-successors.md section
    10) that stores its link like any other and carries every piece, the health history
    included. The body carries only survivor_channel_id; the server re-derives the pairing
    from database ids and refuses one that is no longer a missing channel and a listed one
    with the same stream."""
    from .. import channel_successors as successors
    missing = db.session.get(Channel, channel_id)
    if missing is None:
        return jsonify({'error': 'Channel not found'}), 404

    body = request.get_json(silent=True) or {}
    survivor_id = body.get('survivor_channel_id')
    survivor = db.session.get(Channel, survivor_id) if survivor_id else None
    if survivor is None or survivor.id == missing.id:
        return jsonify({'error': 'Invalid survivor channel'}), 400
    if survivor.stream_url != missing.stream_url:
        return jsonify({'error': 'Channels no longer share a stream URL'}), 409

    cfg = load_config()
    lifecycle = _lifecycle_states_for_channels([missing, survivor], cfg)
    if lifecycle.get(missing.id, (None, None))[0] != 'missing':
        return jsonify({'error': 'Channel is no longer flagged missing'}), 409
    if lifecycle.get(survivor.id, (None, None))[0] == 'missing':
        return jsonify({'error': 'Survivor channel is also missing'}), 409

    try:
        result = successors.accept(missing.id, survivor.id, successors.CARRY_PIECES, cfg=cfg,
                                   surface=successors.SURFACE_REPOINT)
    except successors.ReplaceRefused as err:
        return jsonify({'error': str(err)}), 409
    return jsonify({'success': True,
                    'message': f'"{missing.name}" -> "{survivor.name}": {successors.summary(result)}.'})


def _missing_days_bucket(days: int) -> str:
    if days < 14:
        return '7-14 days'
    if days < 30:
        return '14-30 days'
    if days < 90:
        return '30-90 days'
    return '90+ days'


_MISSING_DAYS_BUCKET_ORDER = ['7-14 days', '14-30 days', '30-90 days', '90+ days']

# Cap on how many blocked-channel rows the preview returns individually (each with a
# link, per the spec in dev/changelog/248) - a count beyond this is summarized rather than
# listed, so a pathological "everything is blocked" case can't bloat the response.
_BLOCKED_LIST_CAP = 200


def _serialize_blocked(channels):
    return [
        {'id': ch.id, 'name': ch.name,
         'url': url_for('channels.channel_detail', channel_id=ch.id)}
        for ch in channels[:_BLOCKED_LIST_CAP]
    ]


class _BadRequestedIds(ValueError):
    """A client-supplied channel_ids list this server will not act on."""


def _parse_requested_ids(raw):
    """None (no explicit-id scope), or the requested ids as a de-duplicated list.

    Raises _BadRequestedIds for anything that is not a list of integers, or a list longer
    than _MAX_REQUESTED_DELETE_IDS. An empty list is a legal request that selects nothing -
    distinct from None, which means the caller is using the account or group scope instead.
    Accepts a comma-separated string as well, so the preview's query string and the delete's
    JSON body spell the same scope the same way.
    """
    if raw is None or raw == '':
        return None
    if isinstance(raw, str):
        raw = [part for part in raw.split(',') if part.strip()]
    if not isinstance(raw, list):
        raise _BadRequestedIds('channel_ids must be a list of channel ids')
    out = []
    seen = set()
    for item in raw:
        try:
            # bool is an int subclass and True would silently read as channel 1.
            if isinstance(item, bool):
                raise TypeError
            cid = whole_number(item)
        except (TypeError, ValueError):
            raise _BadRequestedIds('channel_ids must be a list of channel ids')
        if cid not in seen:
            seen.add(cid)
            out.append(cid)
    if len(out) > _MAX_REQUESTED_DELETE_IDS:
        raise _BadRequestedIds(
            f'Too many channels in one request (limit {_MAX_REQUESTED_DELETE_IDS})')
    return out


def _refusal_reason(requested, eligible, blocked_inuse, blocked_active):
    """None when the delete may proceed, else prose naming why an explicitly-requested
    delete can act on nothing at all.

    Only the explicit-id scopes get one. An account or group sweep that finds nothing
    eligible is a legitimate no-op - "nothing to clean up" - so it keeps returning success
    with a count of zero, exactly as it always has.

    Every state is named: the alternative is answering a delete that did nothing with
    success and a zero count, which is the silence product principle 1 exists against.
    A request mixing several reasons is reported by the one that blocks the most, since
    with nothing eligible there is no partial success to describe.
    """
    if requested is None or eligible:
        return None
    if not requested:
        return 'No channels were selected.'
    n_active, n_inuse = len(blocked_active), len(blocked_inuse)
    n_gone = len(requested) - n_active - n_inuse
    one = len(requested) == 1
    subject = 'That channel' if one else 'None of those channels'
    if n_active >= n_inuse and n_active >= n_gone:
        return (f'{subject} can be deleted - '
                + ('it has' if one else 'they have')
                + ' a recording scheduled or in progress. Cancel or abort it first.')
    if n_inuse >= n_gone:
        return (f'{subject} can be deleted - '
                + ('it is' if one else 'they are')
                + ' in the TV Guide or in a merged channel. Remove '
                + ('it' if one else 'them') + ' from there first.')
    return (f'{subject} can be deleted - '
            + ('it is' if one else 'they are')
            + " still listed in the provider's feed. Only channels the provider has "
              'stopped listing can be deleted.')


def _serialize_not_missing(channel_ids):
    """Name the not-missing ids for display, capped like the blocked lists.

    One keyed query, never a get() per id. An id with no row is rendered from the id
    alone rather than dropped: "a channel that no longer exists" and "a channel still in
    the feed" are different answers and the reader is owed whichever one applies.
    """
    if not channel_ids:
        return []
    shown = channel_ids[:_BLOCKED_LIST_CAP]
    names = {
        cid: name for cid, name in
        db.session.query(Channel.id, Channel.name).filter(Channel.id.in_(shown)).all()
    }
    return [
        {'id': cid,
         'name': names.get(cid, f'Channel #{cid}'),
         'url': url_for('channels.channel_detail', channel_id=cid),
         'exists': cid in names}
        for cid in shown
    ]


def _not_missing_ids(requested, eligible, blocked_inuse, blocked_active):
    """The requested ids that the partition placed nowhere: still listed in the provider's
    feed, or already gone from the database.

    Reported rather than passed over, because on an explicitly-requested delete "nothing
    happened to this one" with no reason given is exactly the silence product principle 1
    exists against. Meaningless for the account and group scopes, whose candidate set is
    derived rather than requested - both send requested=None.
    """
    if requested is None:
        return []
    placed = {ch.id for ch in eligible}
    placed.update(ch.id for ch in blocked_inuse)
    placed.update(ch.id for ch in blocked_active)
    return [cid for cid in requested if cid not in placed]


@channels_bp.route('/api/channels/missing-delete-preview')
def missing_delete_preview():
    """Read-only counts for the bulk-delete-missing-channels modal (dev/changelog/248,
    "Bulk-delete channels missing from the provider feed"). Scoped by account_id the
    same way the Browse page's own filter is - no account_id means all accounts. Also
    scoped by group_id, for the same modal reused on a group/health check's detail page
    (dev/changelog/653). And by an explicit comma-separated channel_ids, for the same
    modal reused as the confirm step of the channel detail page's single delete and the
    Browse tab's selection delete (dev/changelog/772) - and, combined with group_id, that
    same group/health-check page's own selection-delete, narrowed to just the channels
    picked there rather than the whole group. `check=guide` scopes it to what the TV Guide's
    own health check tests, for that check's page."""
    account_id = request.args.get('account_id', type=whole_number)
    group_id = request.args.get('group_id', type=whole_number)
    try:
        guide_check = _parse_check_scope(request.args.get('check'))
        requested_ids = _parse_requested_ids(request.args.get('channel_ids'))
    except _BadRequestedIds as err:
        return jsonify({'error': str(err)}), 400
    cfg = load_config()
    eligible, blocked_inuse, blocked_active = _missing_delete_candidates(
        account_id, cfg, group_id=group_id, channel_ids=requested_ids, guide_check=guide_check)
    not_missing = _not_missing_ids(requested_ids, eligible, blocked_inuse, blocked_active)

    now = datetime.utcnow()
    bucket_counts = {label: 0 for label in _MISSING_DAYS_BUCKET_ORDER}
    for ch in eligible:
        bucket_counts[_missing_days_bucket((now - ch.last_seen_at).days)] += 1

    # The two replacement facts the dialog states first (DESIGN-channel-successors.md section
    # 9): channels with a replacement waiting, which a delete would take out of their groups
    # with their history, and channels already replaced, whose history moves to the channel
    # that took their place. "Waiting" is what the Replacements page lists: a stranded
    # channel, which holds a membership or a guide row - only a group's own delete can reach
    # one, since every other scope leaves a channel in use out of the batch. Batched.
    from .. import channel_successors as successors
    eligible_ids = [ch.id for ch in eligible]
    replaced = successors.replaced_old_ids(eligible_ids)
    stranded = successors.stranded_ids(group_id=group_id) & set(eligible_ids)
    props = successors.proposals([ch for ch in eligible if ch.id in stranded])
    waiting = sum(1 for cid in stranded if props.get(cid))

    account = db.session.get(Account, account_id) if account_id and not group_id else None
    # What the delete does to channel groups: a channel goes from its groups only when these
    # are the last rows of its stream (channel_groups.member_fate()).
    from ..channel_groups import member_fate
    eligible_ids = {ch.id for ch in eligible}

    def _carried_elsewhere(chunk):
        return {pc for pc, cid in db.session.query(Channel.provider_channel_id, Channel.id)
                .filter(Channel.provider_channel_id.in_(chunk)) if cid not in eligible_ids}
    gone, kept = member_fate([ch.provider_channel_id for ch in eligible], _carried_elsewhere)
    group = db.session.get(ChannelGroup, group_id) if group_id else None
    return jsonify({
        # No search lists exactly what the TV Guide's check tests, so that page has no link.
        'search_url': (None if guide_check
                       else _missing_search_url(account_id, group.name if group else None)),
        'success': True,
        'account_name': account.name if account else None,
        'group_channels_removed': gone,
        'group_channels_kept': kept,
        'eligible_count': len(eligible),
        'replacement_waiting_count': waiting,
        'replaced_count': len(replaced),
        'replacements_url': url_for('replacements.review_page', group=group_id),
        # Hidden channels stay eligible for this sweep (decided: hidden means out of the
        # way, not protected), so the preview says how many of the batch the user cannot
        # currently see in the search, rather than a delete count the search header cannot
        # account for.
        'eligible_hidden_count': sum(1 for ch in eligible if ch.hidden),
        'buckets': [{'label': label, 'count': bucket_counts[label]} for label in _MISSING_DAYS_BUCKET_ORDER],
        'blocked_inuse_count': len(blocked_inuse),
        'blocked_inuse': _serialize_blocked(blocked_inuse),
        'blocked_active_count': len(blocked_active),
        'blocked_active': _serialize_blocked(blocked_active),
        'not_missing_count': len(not_missing),
        'not_missing': _serialize_not_missing(not_missing),
    })


def _missing_search_url(account_id, group_name):
    """The Channels search for what the Delete missing channels dialog counts: Status
    Removed (the same missing_channel_expr the sweep reads), in the dialog's account or group,
    hidden channels and those outside a lineup shown, since the sweep takes them too
    (dev/changelog/2202). It lists the
    channels in use the sweep passes over as well; the dialog names those."""
    from dataclasses import replace

    from ..channel_search import OTHER_REMOVED, SearchState, default_standing_for
    params = MultiDict([('f.other', OTHER_REMOVED)])
    if group_name:
        params.add('f.group', group_name)
    elif account_id:
        params.add('f.acct', str(account_id))
    state = SearchState.from_params(params)
    # Hidden channels and those outside an account's lineups: the sweep takes both, and a
    # channel a provider dropped is often out of its lineup too.
    state = replace(state, standing=default_standing_for(state.grain) | {'showhidden', 'showoutside'})
    return f"{url_for('channels.channel_browser')}?{urlencode(state.to_params())}"


@channels_bp.route('/channels/missing-delete', methods=['POST'])
@long_job('Deleting missing channels', kind=admission.KIND_CHANNEL_DELETE)
def missing_delete():
    """Bulk-delete channels missing from the provider feed (dev/changelog/248). A
    deliberate exception to "channels are never hard-deleted"
    (DESIGN-sync-resilience.md §7) for exactly this case: a channel with no candidate to
    re-point to (sync resilience D, changelog/246) that a normal sync will never clean up
    on its own.

    Three scopes, same teardown: a whole account, a group/health check's own channels
    (dev/changelog/653), or an explicitly requested channel_ids set - the detail page's
    single delete, the Browse tab's selection delete (dev/changelog/772), and that same
    group/health-check page's own selection-delete, which sends both a group_id and a
    channel_ids together to narrow the group scope down to just the selection.

    Whichever scope is used, the server recomputes the eligible set itself and never trusts
    a client's claim about it (same shape as repoint_channel's re-validation above). The
    id list narrows WHICH channels are considered; it never asserts that one is missing
    from its feed or that it is unblocked, both of which are re-derived here."""
    body = request.get_json(silent=True) or {}
    raw_account_id = body.get('account_id')
    raw_group_id = body.get('group_id')
    try:
        account_id = whole_number(raw_account_id) if raw_account_id not in (None, '') else None
        group_id = whole_number(raw_group_id) if raw_group_id not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'error': 'account_id and group_id must be whole numbers'}), 400
    try:
        guide_check = _parse_check_scope(body.get('check'))
        requested_ids = _parse_requested_ids(body.get('channel_ids'))
    except _BadRequestedIds as err:
        return jsonify({'error': str(err)}), 400
    # Explicit whenever specific ids were named, group_id or not: a selection-delete
    # inside a group is exactly as "the user asked about these ids" as one with no group
    # at all, and deserves the same refusal/not-missing reporting rather than the silent
    # zero-count a bare group/account sweep gets.
    explicit = requested_ids is not None
    return _missing_delete(account_id, group_id, requested_ids, explicit, load_config(),
                           guide_check=guide_check)


def _missing_delete(account_id, group_id, requested_ids, explicit, cfg, guide_check=False):
    """The delete itself, under its admission ticket (KIND_CHANNEL_DELETE, taken by the
    route's long_job).

    A chunk of channels at a time, each chunk its own committed unit holding the write lock
    for a moment, so every other writer - a recording starting or failing over above all - gets
    in between chunks. One unit over 30,000 channels held the lock long enough to lock the
    scheduler out (dev/docs/BUGS.md 2026-12-07 @ 04:03:39 PM, dev/changelog/1943). Each chunk
    re-checks that its channels are still eligible inside the unit that deletes them, so one a
    recording was scheduled on in the meantime is left, and nothing of it is touched. The
    channels of one replacement chain go in one chunk (_chain_ordered()), so a chain is
    re-pointed past every member the delete takes, as one unit over the whole set did. An
    interrupted delete leaves some channels deleted and the rest not, which is safe: the
    eligible set is worked out afresh by every run. The counters, the duplicate fold and the
    orphaned-group alert run at the end whatever happened to the chunks."""
    from ..recorder import delete_files

    @retry_on_locked()
    def _partition():
        eligible, blocked_inuse, blocked_active = _missing_delete_candidates(
            account_id, cfg, group_id=group_id, channel_ids=requested_ids,
            guide_check=guide_check)
        # What the partition decided is carried back out rather than discarded: an
        # explicitly-requested delete that acted on nothing has to say why, and one that acted
        # on only some of what was asked has to say how many it left.
        skipped = {
            'blocked_inuse_count': len(blocked_inuse),
            'blocked_active_count': len(blocked_active),
            'not_missing_count': len(_not_missing_ids(
                requested_ids if explicit else None,
                eligible, blocked_inuse, blocked_active)),
        }
        refusal = _refusal_reason(
            requested_ids if explicit else None, eligible, blocked_inuse, blocked_active)
        ids = sorted(ch.id for ch in eligible)
        accounts, groups = set(), set()
        for chunk in chunked(ids, _DELETE_CHUNK_SIZE):
            accounts.update(a for (a,) in db.session.query(Channel.account_id)
                            .filter(Channel.id.in_(chunk)).distinct())
            # Which groups are about to lose a member, read while the membership rows still
            # exist. Any of them left in the TV Guide with nothing switched on for recording
            # is DESIGN-channel-groups-model.md 15's breach path 3 with nobody present to
            # confirm it, so it gets an alert at the end rather than an action here.
            # Asked by the row's provider channel, so a row that is not its stream's lead
            # carrier finds its group too.
            groups.update(gid for (_cid, gid) in memberships_of_channels_q(
                ChannelGroupMember.group_id).filter(Channel.id.in_(chunk)))
        chunks = _chain_ordered(ids)
        db.session.rollback()
        return chunks, skipped, refusal, accounts, groups

    chunks, skipped, refusal, touched_accounts, touched_groups = _partition()
    # Only the explicit-id scopes produce a refusal. An account or group sweep with nothing
    # eligible is a legitimate no-op ("nothing to clean up"), not a request that failed.
    if refusal is not None:
        log.info('Channel delete refused (%d requested): %s', len(requested_ids), refusal)
        return jsonify({'error': refusal}), 409
    total = sum(len(c) for c in chunks)
    long_jobs.report(done=0, total=total)

    @retry_on_locked()
    def _delete_chunk_and_commit(chunk, still_going):
        # Re-checked inside the unit that deletes: between chunks a recording may have been
        # scheduled on one of these, or it may have gone into the guide or a group.
        now_ids = [ch.id for ch in _missing_delete_candidates(
            account_id if group_id is None else None, cfg, group_id=group_id,
            channel_ids=chunk, guide_check=guide_check)[0]]
        paths, pips, unlinked = [], set(), 0
        if now_ids:
            unlinked, paths = delete_channel_chunk(now_ids, still_going, cfg, pips)
        db.session.commit()
        return len(now_ids), len(chunk) - len(now_ids), unlinked, paths, pips

    totals = {'deleted': 0, 'unlinked': 0, 'kept': 0}
    screenshot_paths, pip_rows = [], set()
    broken = []
    remaining = {i for c in chunks for i in c}
    try:
        for chunk in chunks:
            n, kept, unlinked, paths, pips = _delete_chunk_and_commit(chunk, set(remaining))
            remaining.difference_update(chunk)
            totals['deleted'] += n
            totals['kept'] += kept
            totals['unlinked'] += unlinked
            screenshot_paths.extend(paths)
            pip_rows.update(pips)
            long_jobs.report(done=totals['deleted'] + totals['kept'], total=total)
    except BaseException:
        # A chunk that failed on anything but a lock left its transaction open with part of
        # its deletes in it: never let the counting below commit half a chunk.
        db.session.rollback()
        raise
    finally:
        if totals['deleted']:
            long_jobs.report(text='recounting')
            _after_channels_deleted(touched_accounts)
            delete_files(screenshot_paths)
        if touched_groups:
            broken = report_orphaned_guide_groups(
                touched_groups, cause='The channels it could record from were deleted as '
                                      'missing from the provider.')
        pip_channels.refresh_detached(pip_rows, 'channel')
    log.info('Missing-channel bulk delete: %d channel(s) deleted (account_id=%s, group_id=%s, '
             'requested=%s), %d terminal recording(s) unlinked, %d left because they were no '
             'longer eligible when their chunk came', totals['deleted'], account_id, group_id,
             len(requested_ids) if requested_ids is not None else None, totals['unlinked'],
             totals['kept'])
    return jsonify({
        'success': True,
        'deleted_count': totals['deleted'],
        'recordings_preserved': totals['unlinked'],
        # Named in the response as well as alerted: the user IS present for this one, they
        # are just not looking at those groups. Telling them here is cheaper than making
        # them find the alert.
        'broken_guide_groups': len(broken),
        # Channels that were eligible when the delete started and no longer were when their
        # chunk was reached (a recording scheduled on one, say, or it was seen again): left,
        # and counted.
        'kept_count': totals['kept'],
        # Same reasoning one step down: a selection delete that took 7 of the 10 asked for
        # reports the 3 it left and why, rather than letting the count quietly disagree
        # with what was selected. All zero for the account and group sweeps.
        **skipped,
    })


def delete_channel_chunk(now_ids, still_going, cfg, pip_rows, collect_paths=True,
                         member_reason='its last row was deleted', certain=False):
    """One chunk of a channel delete, everything a channel row holds and the rows last, in
    the caller's transaction: the missing-channel delete's chunk and the account delete's
    (dev/changelog/2148). `still_going` is every row the whole delete has yet to take,
    these included, so what moves to a row that stays never lands on one a later chunk
    takes. `certain` says every row of `still_going` does go (an account's delete), where the
    missing-channel delete asks each chunk again and may keep some: only then is what a
    provider channel holds taken down ahead of its last row, and a scheduled recording kept
    off the rows still to go. Does not commit. Returns (finished recordings unlinked, screenshot paths to
    unlink once the commit is in; none when `collect_paths` is off, for a caller that read
    them all before its first chunk)."""
    # A replacement link naming one of these moves the history the channel that replaced it
    # was counting onto that channel, before the tests and events go
    # (dev/docs/DESIGN-channel-successors.md section 7) - and before the screenshot paths
    # are read, so a moved test keeps its file. An answer keeping a channel off games moves
    # to a copy no later chunk deletes (dev/changelog/1889).
    from ..channel_successors import before_channel_delete
    before_channel_delete(now_ids, cfg)
    channel_avoids.forget_channels(now_ids, going=still_going)
    clear_guide_listings_pins_on(now_ids)
    # What these rows observed about their stream stays with the stream, on a row another
    # account still has (dev/changelog/2042). Then the copies on other accounts are owed a
    # replay, queued while the rows and observations exist: they stop reading whatever did
    # go with these rows.
    from ..health_recompute import keep_stream_history
    keep_stream_history(now_ids, going=still_going)
    duplicate_streams.queue_rescores_for_deleted(now_ids)
    paths = []
    if collect_paths:
        # Screenshot files are not rows and do not go with them (CLAUDE.md "teardown
        # releases everything the create path acquired"): their paths are read while the
        # tests that carry them still exist, and unlinked once the rows are gone for good.
        paths = [p for (p,) in db.session.query(ChannelTest.screenshot_path)
                 .filter(ChannelTest.channel_id.in_(now_ids))
                 .filter(ChannelTest.screenshot_path.isnot(None))]
        paths.extend(manual_screenshot_paths(cfg, now_ids))
    return _delete_channel_rows(now_ids, pip_rows, going=still_going if certain else None,
                                member_reason=member_reason), paths


def _delete_channel_rows(ids, pip_rows, going=None,
                         member_reason='its last row was deleted') -> int:
    """Every row of these channels, the channels last. Does not commit. Returns how many
    finished recordings were unlinked from them. `going` is every row the caller's whole
    delete takes, when these are one chunk of it: a scheduled recording is never moved onto
    a row a later chunk deletes.

    A group member is a provider channel and outlives one account's row of it: it goes only
    when these were the last rows of its stream (drop_members_without_carrier())."""
    # No recording on an eligible channel is still capturing: an active one blocks it.
    unlinked = detach_channel_references(ids, pip_rows=pip_rows, going=going)
    streams = {pc for (pc,) in db.session.query(Channel.provider_channel_id).filter(
        Channel.id.in_(ids), Channel.provider_channel_id.isnot(None)).distinct()}
    # The other rows of the streams these are copies of: one of them is the row its
    # provider channel shows as once the kept copy is gone, and a group member reads that
    # row, so it is chosen here and not at the recompute that ends the job.
    siblings = [cid for (cid,) in db.session.query(Channel.id).filter(
        Channel.provider_channel_id.in_(sorted(streams)), Channel.id.notin_(ids))] if streams else []
    # The guide is the provider channel's (dev/changelog/2039): it goes with the last row
    # of a stream, asked before the rows go, and a stream another account still carries
    # keeps its listings, keys and override.
    from ..epg_sources import forget_provider_channels, owe_resolve_for_shared_rows
    forget_provider_channels(provider_channels.losing_last_carrier(ids))
    # One another row still shows is resolved again without these rows, once this commits.
    owe_resolve_for_shared_rows(ids)
    for model in (ChannelTest, ChannelEvent,
                  # A query-level delete skips Channel.health_exclusions' ORM cascade.
                  ChannelHealthExclusion):
        db.session.query(model).filter(model.channel_id.in_(ids)).delete(
            synchronize_session=False)
    db.session.query(Channel).filter(Channel.id.in_(ids)).delete(synchronize_session=False)
    duplicate_streams.rerank(siblings)
    drop_members_without_carrier(streams, member_reason)
    return unlinked


def _chain_ordered(ids) -> list:
    """`ids` (sorted) in chunks of about _DELETE_CHUNK_SIZE, the channels one replacement chain
    links (A replaced by B, B by C) always in one chunk: before_channel_delete() re-points a
    chain past every member it is handed, so a chain split across chunks would end on a
    channel the next chunk deletes. A chain longer than a chunk makes its chunk longer."""
    from ..database import ChannelReplacement
    going = set(ids)
    parent = {}

    def root(x):
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    for chunk in chunked(ids, _DELETE_CHUNK_SIZE):
        for old, new in db.session.query(ChannelReplacement.old_channel_id,
                                         ChannelReplacement.new_channel_id).filter(db.or_(
                ChannelReplacement.old_channel_id.in_(chunk),
                ChannelReplacement.new_channel_id.in_(chunk))):
            if old in going and new in going:
                parent[root(old)] = root(new)
    members = {}
    for i in ids:
        members.setdefault(root(i), []).append(i)
    out, current, placed = [], [], set()
    for i in ids:
        r = root(i)
        if r in placed:
            continue
        placed.add(r)
        if current and len(current) + len(members[r]) > _DELETE_CHUNK_SIZE:
            out.append(current)
            current = []
        current.extend(members[r])
    if current:
        out.append(current)
    return out


def _after_channels_deleted(account_ids) -> None:
    """The stored numbers a bulk delete leaves stale, recomputed once at its end.

    account.channel_count/epg_entry_count and the duplicate fold's columns are stored values
    that only self-heal on the next full sync (_mark_success_and_commit in app/accounts.py,
    duplicate_streams.recompute()) - a bulk delete is exactly the kind of out-of-band change
    that leaves them stale (dashboard/accounts-page counts wrong; surviving channels still
    flagged DUP) without an explicit recompute here, and repeated real syncs aren't always an
    option (provider rate limiting). A deleted channel also leaves every rule that matched it
    (dev/changelog/1291)."""
    @retry_on_locked()
    def _recount_and_commit():
        for acct_id in account_ids:
            acct = db.session.get(Account, acct_id)
            if acct is None:
                continue
            acct.channel_count = Channel.query.filter_by(account_id=acct_id).count()
            acct.epg_entry_count = account_listing_count(acct_id)
        # This delete removes rows outright rather than going through channel_hiding's one
        # recompute, so it is the one other caller of the counter that recompute() would
        # otherwise keep in sync on its own - a deleted hidden channel must leave the count.
        channel_hiding.refresh_hidden_channel_counts(account_ids)
        duplicate_streams.recompute()
        db.session.commit()

    _recount_and_commit()
    channel_hiding.refresh_rule_stats_and_commit()


@channels_bp.route('/api/channels/<int:channel_id>/test-now', methods=['POST'])
def test_channel_now(channel_id):
    """One-off "does this play right now?" test for a single channel (channel detail page).

    Not a health check and not a job: it writes a plain ChannelTest with job_id NULL, so
    it feeds the lifetime score and the channel's Test History without leaving a job or a
    group behind. Both gates are checked here so the user is told why nothing
    happened rather than watching a run that never starts:
      - the tester runs one thing at a time globally;
      - the account's connection limit is shared with recordings.
    The limit peek can still lose a race with a recording starting in between, which
    run_channel_test()'s own try_acquire() catches - that is the authority, this is the
    explanation.

    An optional `profile_id` in the body runs the test on that health check profile's
    settings instead of the default ones (dev/changelog/2204). It tests the channel whatever a
    profile skips."""
    from ..channel_tester import get_status, resolve_health_check_settings, run_single_channel_test
    from .. import connection_limits as connlim

    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404

    settings = None
    raw_profile = (request.get_json(silent=True) or {}).get('profile_id')
    if raw_profile not in (None, ''):
        try:
            profile = db.session.get(HealthCheckProfile, whole_number(raw_profile))
        except (TypeError, ValueError):
            profile = None
        if profile is None:
            return jsonify({'error': 'Health check profile not found'}), 400
        settings = resolve_health_check_settings(load_config().get('channel_testing', {}), profile)

    if get_status()['is_running']:
        return jsonify({'error': 'A health check is already running - please wait for it to finish'}), 409
    if connlim.at_limit(channel.account_id):
        from ..account_blocks import blocked_reason
        blocked = blocked_reason(channel.account_id, channel.account.name, capital=True)
        if blocked:
            return jsonify({'error': f'{blocked}, so nothing is '
                                     f'tested on it until then.'}), 409
        return jsonify({'error': f'{channel.account.name} is at its connection limit right now '
                                 f'(a recording or another test is using it)'}), 409

    app = current_app._get_current_object()
    threading.Thread(target=run_single_channel_test, args=(app, channel_id, settings),
                     daemon=True, name=f'test-now-{channel_id}').start()
    return jsonify({'success': True,
                    'message': f'Testing "{channel.name}" now - this page updates itself when it finishes.'})


#: The most tests one read of a channel's tests returns.
_TESTS_PAGE = 50


@channels_bp.route('/api/channels/<int:channel_id>/tests')
def channel_tests_json(channel_id):
    """The tests run on this channel row itself, oldest first, at most _TESTS_PAGE of them: the
    ones with ids above `after`, or with no `after` the newest. For a script that started one
    with test-now and reads what it measured (dev/changelog/2204): it reads the newest id first,
    then asks for what came after it. A test still running has `finished` false. Only the
    row's own tests, never another row's of its stream, so a caller knows which test it caused."""
    from .channel_tests import _build_test_dict, _test_status_label
    from ..stream_outcome import stored_outcome
    if db.session.get(Channel, channel_id) is None:
        return jsonify({'error': 'Channel not found'}), 404
    raw_after = request.args.get('after')
    q = ChannelTest.query.filter(ChannelTest.channel_id == channel_id)
    if raw_after in (None, ''):
        rows = q.order_by(ChannelTest.id.desc()).limit(_TESTS_PAGE).all()[::-1]
    else:
        try:
            after = whole_number(raw_after)
        except ValueError:
            return jsonify({'error': 'after must be a test id'}), 400
        rows = q.filter(ChannelTest.id > after).order_by(ChannelTest.id).limit(_TESTS_PAGE).all()
    tests = []
    for t in rows:
        out = _build_test_dict(t)
        # The global duration, which a test on a profile did not ask for: left out rather than
        # shown as a number nobody could explain.
        out.pop('expected_duration_seconds', None)
        out.update({
            'channel_id': t.channel_id,
            'job_id': t.job_id,
            'game_check_event_id': t.game_check_event_id,
            'pre_check_recording_id': t.pre_check_recording_id,
            'finished': t.test_ended_at is not None,
            'result': _test_status_label(t) if t.test_ended_at is not None else None,
            'outcome': stored_outcome(t) if t.test_ended_at is not None else None,
            'ended_at': fmt_utils.iso_or_none(t.test_ended_at),
            'scope': t.scope,
            'not_counted': t.not_counted,
            'not_counted_event_id': t.not_counted_event_id,
            'carrier_account_id': t.carrier_account_id,
            'screenshot_url': (url_for('channel_tests.serve_screenshot',
                                       filename=out['screenshot_filename'])
                               if out.get('screenshot_filename') and not out.get('screenshot_pruned')
                               else None),
        })
        tests.append(out)
    return jsonify({'success': True, 'tests': tests})


@channels_bp.route('/channels/<int:channel_id>/notes', methods=['POST'])
@retry_on_locked()
def update_channel_notes(channel_id):
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404
    channel_answers.store(
        channel, notes=(request.get_json(silent=True) or {}).get('notes', '').strip() or None)
    db.session.commit()
    return jsonify({'success': True, 'notes': channel.notes or ''})


#: EpgChannelKey.key's column width.
_EPG_KEY_MAX = 255


def _subscribed_source(channel, raw_source_id):
    """The EpgSource `raw_source_id` names, if the channel's account reads it - a key is
    only meaningful in a file the channel is matched against. None otherwise."""
    from ..database import EpgSource, EpgSourceSubscription
    try:
        source_id = whole_number(raw_source_id)
    except (TypeError, ValueError):
        return None
    if EpgSourceSubscription.query.filter_by(source_id=source_id,
                                             account_id=channel.account_id).first() is None:
        return None
    return db.session.get(EpgSource, source_id)


def _write_for_subscribed_source(channel_id, raw_source_id, write):
    """Run `write(channel, source)` and commit it as one retried unit, for a write to a
    channel's listings from one source its account reads. (200, what `write` returned), or
    (status, message) when the channel is gone, the account does not read the source, or an
    import is writing the same rows: a key or an offset write deletes and re-inserts the
    channel's rows for the source, and a running import read the old value."""
    from ..epg_sources import refresh_busy_message, refreshing_source_names

    @retry_on_locked()
    def _set_and_commit():
        channel = db.session.get(Channel, channel_id)
        if channel is None:
            return 404, 'Channel not found'
        source = _subscribed_source(channel, raw_source_id)
        if source is None:
            return 400, "That EPG source isn't one this channel's account reads."
        busy = refreshing_source_names([channel.account_id], [source.id])
        if busy:
            return 409, refresh_busy_message(busy)
        result = write(channel, source)
        db.session.commit()
        return 200, result

    return _set_and_commit()


@channels_bp.route('/api/channels/<int:channel_id>/epg-key', methods=['POST'])
def set_channel_epg_key(channel_id):
    """Body {source_id, key}; a blank key clears it. The channel page's Set key / Clear key
    (DESIGN-epg-sources.md §6.1, §9.3), through the one writer."""
    from ..epg_sources import case_sensitive_matching, set_channel_key
    data = request.get_json(silent=True) or {}
    key = data.get('key')
    if key is not None and not isinstance(key, str):
        return jsonify({'error': 'key must be text'}), 400
    key = (key or '').strip()
    if len(key) > _EPG_KEY_MAX:
        return jsonify({'error': f'An EPG key is at most {_EPG_KEY_MAX} characters.'}), 400
    case_sensitive = case_sensitive_matching(load_config())

    status, result = _write_for_subscribed_source(
        channel_id, data.get('source_id'),
        lambda channel, source: set_channel_key(channel, source, key, case_sensitive=case_sensitive))
    if status != 200:
        return jsonify({'error': result}), status
    if result is None:
        return jsonify({'success': True, 'changed': False, 'message': 'Nothing changed.'})
    from ..epg_scorecard import recheck_soon
    recheck_soon(f'EPG key changed on channel #{channel_id}')
    return jsonify({'success': True, 'changed': True, 'outcome': result.outcome,
                    'message': result.detail})


@channels_bp.route('/api/channels/<int:channel_id>/epg-offset', methods=['GET'])
def suggest_channel_epg_offset(channel_id):
    """?source_id= - the offset that would line this source up with another of the channel's
    (epg_sources.suggest_offset()), for the Set time offset dialog to show. Writes nothing."""
    from ..epg_sources import offset_words, suggest_offset
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404
    source = _subscribed_source(channel, request.args.get('source_id'))
    if source is None:
        return jsonify({'error': "That EPG source isn't one this channel's account reads."}), 400
    found = suggest_offset(channel, source.id)
    if found is not None:
        found = {**found, 'gap_words': offset_words(found['gap']),
                 'words': offset_words(found['minutes']) if found['minutes'] else 'no offset'}
    return jsonify({'success': True, 'suggestion': found})


@channels_bp.route('/api/channels/<int:channel_id>/epg-offset', methods=['POST'])
def set_channel_epg_offset(channel_id):
    """Body {source_id, minutes}: move this channel's listings from one source that much
    later, below zero for earlier, 0 to stop. The channel page's Set time offset
    (dev/changelog/2289), through the one writer."""
    from ..epg_sources import MAX_OFFSET_MINUTES, case_sensitive_matching, set_channel_offset
    data = request.get_json(silent=True) or {}
    minutes = data.get('minutes')
    if not is_whole(minutes):
        return jsonify({'error': 'minutes must be a whole number'}), 400
    if abs(minutes) > MAX_OFFSET_MINUTES:
        return jsonify({'error': 'Listings can be moved at most 24 hours either way.'}), 400
    case_sensitive = case_sensitive_matching(load_config())

    status, result = _write_for_subscribed_source(
        channel_id, data.get('source_id'),
        lambda channel, source: set_channel_offset(channel, source, minutes,
                                                   case_sensitive=case_sensitive))
    if status != 200:
        return jsonify({'error': result}), status
    if result is None:
        return jsonify({'success': True, 'changed': False, 'message': 'Nothing changed.'})
    from ..epg_scorecard import recheck_soon
    recheck_soon(f'EPG time offset changed on channel #{channel_id}')
    return jsonify({'success': True, 'changed': True, 'message': f'{result}.'})


@channels_bp.route('/api/channels/<int:channel_id>/epg-source-override', methods=['POST'])
def set_channel_epg_source_override(channel_id):
    """Body {source_id}; null clears it. The channel page's Use this source / Clear
    override (DESIGN-epg-sources.md §6.2, §9.3), through the one writer. Only a source the
    channel's account reads can be chosen; clearing is always allowed, including an
    override on a source the account has since stopped reading."""
    from ..epg_sources import (case_sensitive_matching, refresh_busy_message,
                               refreshing_source_names, set_source_override)
    raw = (request.get_json(silent=True) or {}).get('source_id')
    if raw is not None and not is_whole(raw):
        return jsonify({'error': 'source_id must be a source id or null'}), 400
    case_sensitive = case_sensitive_matching(load_config())

    @retry_on_locked()
    def _set_and_commit():
        channel = db.session.get(Channel, channel_id)
        if channel is None:
            return 404, 'Channel not found'
        source = None
        if raw is not None:
            source = _subscribed_source(channel, raw)
            if source is None:
                return 400, "That EPG source isn't one this channel's account reads."
        # An import resolving this channel's winner at the same time would race the moves.
        busy = refreshing_source_names([channel.account_id])
        if busy:
            return 409, refresh_busy_message(busy)
        change = set_source_override(channel, source, case_sensitive=case_sensitive)
        db.session.commit()
        return 200, change

    status, result = _set_and_commit()
    if status != 200:
        return jsonify({'error': result}), status
    if result is None:
        return jsonify({'success': True, 'changed': False, 'message': 'Nothing changed.'})
    from ..epg_scorecard import recheck_soon
    recheck_soon(f'EPG source override changed on channel #{channel_id}')
    return jsonify({'success': True, 'changed': True, 'state': result.state,
                    'message': result.detail})


@channels_bp.route('/api/channels/<int:channel_id>/epg-key/lookup', methods=['GET'])
def lookup_channel_epg_key(channel_id):
    """?source_id=&q= - the Set key dialog's search over one source's channel list."""
    from ..epg_sources import has_directory, search_directory
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404
    source = _subscribed_source(channel, request.args.get('source_id'))
    if source is None:
        return jsonify({'error': "That EPG source isn't one this channel's account reads."}), 400
    return jsonify({'success': True, 'refreshed': has_directory(source.id),
                    'results': search_directory(source.id, request.args.get('q', ''))})


@channels_bp.route('/channels/<int:channel_id>/default-profile', methods=['POST'])
@retry_on_locked()
def update_channel_default_profile(channel_id):
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404
    raw = (request.get_json(silent=True) or {}).get('profile_id')
    profile_id = whole_number_or_none(raw) if raw not in (None, '') else None
    if profile_id is None and raw not in (None, ''):
        return jsonify({'error': 'profile_id must be a recording profile id'}), 400
    channel_answers.store(channel, default_profile_id=profile_id)
    db.session.commit()
    return jsonify({'success': True, 'default_profile_id': channel.default_profile_id})


@channels_bp.route('/channels/<int:channel_id>/pace-realtime', methods=['POST'])
@retry_on_locked()
def update_channel_pace_realtime(channel_id):
    """Body {pace_realtime: true | false | null}; null follows ffmpeg.pace_realtime.

    The one route that writes a channel's pacing - a user's answer, which the watchdog's
    automatic pacing never writes (dev/changelog/997)."""
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404
    data = request.get_json(silent=True) or {}
    value = data.get('pace_realtime', 'missing')
    if not (value is None or isinstance(value, bool)):
        return jsonify({'error': 'pace_realtime must be true, false or null'}), 400
    channel_answers.store(channel, pace_realtime=value)
    db.session.commit()
    return jsonify({'success': True, 'pace_realtime': channel.pace_realtime})


@channels_bp.route('/channels/<int:channel_id>/health-adjustment', methods=['POST'])
@retry_on_locked()
def update_health_adjustment(channel_id):
    """JSON: the offset and its reason are rows of the channel page's Settings tab, each saved
    as it changes (dev/changelog/2101), beside the notes and default-profile endpoints."""
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404

    data = request.get_json(silent=True) or {}
    try:
        adjustment = whole_number(data.get('adjustment') or 0)
    except (TypeError, ValueError):
        adjustment = 0
    set_manual_adjustment(channel, adjustment, data.get('note'))
    db.session.commit()
    return jsonify({'success': True, 'adjustment': channel.manual_health_adjustment,
                    'note': channel.manual_health_note or ''})


# ---------------------------------------------------------------------------
# Health score rollback - reset, and step back one observation
# ---------------------------------------------------------------------------

_ROLLBACK_ACTIONS = ('reset', 'step_back')


@channels_bp.route('/channels/<int:channel_id>/health/rollback', methods=['POST'])
def rollback_health_score(channel_id):
    """Unwind observations from a channel's health score, by hand.

    `action` is 'reset' (stop counting every observation - the channel goes back to having
    no score at all, as if it had never been tested) or 'step_back' (stop counting the
    single newest one, repeatable). Both are one replay of what remains, not a subtraction:
    app/health_recompute.py explains why, and holds the engine.

    Returns the fresh preview alongside the result, so the page can restate how many
    step-backs are left without a second round trip.
    """
    from ..health_recompute import apply_rollback, rollback_preview

    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404

    action = (request.get_json(silent=True) or {}).get('action')
    if action not in _ROLLBACK_ACTIONS:
        return jsonify({'error': "action must be 'reset' or 'step_back'"}), 400

    cfg = load_config()

    @retry_on_locked()
    def _rollback_and_commit():
        ch = db.session.get(Channel, channel_id)
        result = apply_rollback(ch, action, cfg)
        if result is None:
            return None
        db.session.commit()
        return result

    result = _rollback_and_commit()
    if result is None:
        return jsonify({'error': 'This channel has no observations left to unwind - its '
                                 'health score is already reset'}), 409

    return jsonify({'success': True, 'result': result,
                    'preview': rollback_preview(channel, cfg)})


def _deletable_test_or_error(channel_id, test_id):
    """(channel, test, None) or (None, None, error response) for a per-test delete.

    The test must belong to the channel named in the URL - the page never decides that
    (CLAUDE.md, enforcement lives server-side). A test the tester is still running against
    is refused: its results are written back to the row when it finishes, and its score
    would then blend into the channel with no test left on record behind it.
    """
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return None, None, (jsonify({'error': 'Channel not found'}), 404)
    test = db.session.get(ChannelTest, test_id)
    if test is None or test.channel_id != channel_id:
        return None, None, (jsonify({'error': 'Health check not found on this channel'}), 404)
    status = get_status()
    if (test.test_ended_at is None and status['is_running']
            and channel_id in testing_channel_ids(status)):
        return None, None, (jsonify({'error': 'This health check is still running - '
                                              'wait for it to finish'}), 409)
    return channel, test, None


@channels_bp.route('/api/channels/<int:channel_id>/tests/<int:test_id>/delete-preview')
def preview_delete_channel_test(channel_id, test_id):
    """What deleting one health check would do to the score, for the confirm dialog.

    Asked per click rather than rendered per row: each answer is a full replay of the
    channel's ledger, and a Test History page can list every test the channel has.
    """
    from ..health_recompute import preview_test_deletion

    channel, test, error = _deletable_test_or_error(channel_id, test_id)
    if error:
        return error
    return jsonify({'success': True,
                    'preview': preview_test_deletion(channel, test, load_config())})


@channels_bp.route('/api/channels/<int:channel_id>/tests/<int:test_id>/delete', methods=['POST'])
def delete_channel_test(channel_id, test_id):
    """Delete one health check - the row and its screenshot - and replay the score without it.

    app/health_recompute.py::apply_test_deletion holds the reasoning for deleting rather
    than excluding, and the replay itself.
    """
    from ..health_recompute import apply_test_deletion
    from ..recorder import delete_files

    _, _, error = _deletable_test_or_error(channel_id, test_id)
    if error:
        return error

    cfg = load_config()

    @retry_on_locked()
    def _delete_and_commit():
        ch = db.session.get(Channel, channel_id)
        t = db.session.get(ChannelTest, test_id)
        if t is None or t.channel_id != channel_id:
            return None, []
        result, paths = apply_test_deletion(ch, t, cfg)
        db.session.commit()
        return result, paths

    result, paths = _delete_and_commit()
    if result is None:
        return jsonify({'error': 'Health check not found on this channel'}), 404
    delete_files(paths)
    return jsonify({'success': True, 'result': result})


# ---------------------------------------------------------------------------
# Hiding
# ---------------------------------------------------------------------------

#: The JSON body's `override` value, as a tri-state. Spelled as the column rather than as a
#: verb ("hide"/"show") because the third value is the one that matters: undoing a hand-hide
#: means going back to following the rules, which is NOT the same as asserting "never hide
#: this channel" - that is False, and it survives every rule written afterwards.
_OVERRIDE_VALUES = (True, False, None)


def _parse_override(data):
    """The requested override, or ValueError. `is`, not `in`: True and 1 hash equal, so a
    membership test would accept a JSON `1` for a column three functions read as a
    tri-state. `_BadRequestedIds` is a ValueError too, so one `except` covers both parsers."""
    if 'override' not in data:
        raise ValueError('override is required: true, false or null')
    raw = data['override']
    if not any(raw is v for v in _OVERRIDE_VALUES):
        raise ValueError('override must be true, false or null')
    return raw


@channels_bp.route('/channels/<int:channel_id>/hide', methods=['POST'])
def hide_channel(channel_id):
    """Set one channel's hide override by hand, and rewrite its effective answer.

    A channel in the TV Guide or in a channel group is NOT refused - the override is stored
    and the channel keeps showing up until that membership goes away, at which point it
    hides itself. The response says which happened, and the page renders the sentence
    `channel_hiding.hide_state()` builds rather than wording it a second time.

    The answer is about the channel, so it is written to every account's row of the stream
    (provider_channels.with_other_carriers()): hiding one copy alone would leave the channel
    listed under the next (dev/changelog/2030).
    """
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404
    try:
        override = _parse_override(request.get_json(silent=True) or {})
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    # One retried unit over the whole read-modify-write - the override, the event and the
    # recompute that reads them - with the re-fetch inside the closure, since a rollback
    # expires the pending attribute change a retry would otherwise silently drop.
    @retry_on_locked()
    def _do_hide_and_commit():
        ids = provider_channels.with_other_carriers([channel_id])
        moved = False
        for ch in Channel.query.filter(Channel.id.in_(ids)).order_by(Channel.id):
            if ch.id == channel_id:
                moved = channel_hiding.set_hidden_override(ch, override)
            else:
                channel_hiding.set_hidden_override(ch, override,
                                                   extra={'set_with_its_stream': True})
        channel_hiding.recompute(ids)
        db.session.commit()
        return moved

    from ..epg_sources import keyed_channel_ids
    moved = _do_hide_and_commit()
    fresh = db.session.get(Channel, channel_id)
    in_group = bool(channel_hiding.channels_in_any_group([channel_id]))
    # Read after the commit, so it sees the purge the recompute just ran rather than the
    # entries that existed a moment ago.
    epg_gap = (not fresh.hidden and bool(keyed_channel_ids([fresh]))
               and EPGEntry.query.filter(
                   EPGEntry.provider_channel_id == fresh.provider_channel_id).count() == 0)
    return jsonify({'success': True, 'moved': moved,
                    'hide': channel_hiding.hide_state(fresh, in_group=in_group,
                                                      epg_gap=epg_gap)})


@channels_bp.route('/api/channels/hide', methods=['POST'])
def hide_channels_bulk():
    """Hide (or un-hide) a selection from the channel search.

    Deferral is what makes this a batch rather than an all-or-nothing: 100 selected channels
    of which 1 is in the guide hides 99 and reports the 1 by name, instead of failing the
    whole request over one row. That is deliberate, and it is the same shape a rule match
    takes, so the two doors cannot disagree about what protection means.

    A row of that search is a provider channel, so each selected row brings every account's
    row of its stream (provider_channels.with_other_carriers()); the counts in the answer
    are of the rows asked for.
    """
    data = request.get_json(silent=True) or {}
    try:
        ids = _parse_requested_ids(data.get('channel_ids'))
        override = _parse_override(data)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if not ids:
        return jsonify({'error': 'Select some channels first.'}), 400

    @retry_on_locked()
    def _do_bulk_hide_and_commit():
        # Re-fetched inside the closure, per the retry rule: a rolled-back session expires
        # every pending change, so a retry that reused rows fetched outside would commit an
        # empty transaction and report success.
        asked = set(ids)
        every = provider_channels.with_other_carriers(ids)
        rows = [ch for piece in chunked(every, 500)
                for ch in Channel.query.filter(Channel.id.in_(piece))]
        for ch in rows:
            channel_hiding.set_hidden_override(
                ch, override, extra=None if ch.id in asked else {'set_with_its_stream': True})
        channel_hiding.recompute([ch.id for ch in rows])
        db.session.commit()
        return [ch.id for ch in rows if ch.id in asked]

    found = _do_bulk_hide_and_commit()
    if not found:
        return jsonify({'error': 'None of those channels exist any more.'}), 404

    from ..epg_sources import keyed_channel_ids
    # After the commit, so these read the recomputed answer rather than the pre-flush one.
    fresh = Channel.query.filter(in_ids(Channel.id, found)).order_by(Channel.name).all()
    deferred = [{'id': ch.id, 'name': ch.name} for ch in fresh if ch.hidden_deferred]
    hidden = sum(1 for ch in fresh if ch.hidden)
    # How many of the now-visible ones have no guide data left - hiding deleted it and
    # un-hiding does not fetch it back. One grouped query for the whole batch rather than a
    # count per row, since a selection here is routinely thousands of channels.
    visible_keyed = keyed_channel_ids([ch for ch in fresh if not ch.hidden])
    epg_gap = 0
    if visible_keyed:
        # Asked of each row's provider channel, which is what holds the listings.
        streams = {ch.id: ch.provider_channel_id for ch in fresh if ch.id in visible_keyed}
        with_entries = {row[0] for piece in chunked(sorted(set(streams.values())), 500)
                        for row in db.session.query(EPGEntry.provider_channel_id).filter(
                            EPGEntry.provider_channel_id.in_(piece)).distinct()}
        epg_gap = sum(1 for pc in streams.values() if pc not in with_entries)
    return jsonify({'success': True, 'requested': len(ids), 'matched': len(found),
                    'hidden': hidden, 'deferred': deferred, 'epg_gap': epg_gap,
                    'missing': len(ids) - len(found)})


def _comparison_summary(c, active_name: str, other_name: str, until_text: str) -> list[str]:
    """What a comparison found, in sentences - every count it judged on, so a verdict can
    always be checked against the rows below it."""
    from ..epg_sources import (CMP_DESCRIPTIONS, CMP_IDENTICAL, CMP_MOSTLY, CMP_NO_OVERLAP,
                               CMP_SHIFTED, CMP_UNRELATED)
    out = []
    if c.verdict == CMP_NO_OVERLAP:
        out.append('The two list no time in common from now on, so there is nothing to compare.')
    elif c.verdict == CMP_IDENTICAL:
        out.append(f'All {counted(c.compared, "program")} match.')
    elif c.verdict == CMP_DESCRIPTIONS:
        out.append(f'All {counted(c.compared, "program")} match, but only one side describes '
                   f'{c.description_gaps:,} of them: {active_name} has a description on '
                   f'{c.described_active:,}, {other_name} on {c.described_other:,}.')
    elif c.verdict == CMP_UNRELATED:
        out.append(f'Only {c.same + c.moved:,} of {counted(c.compared, "program")} match - '
                   'probably not the same channel.')
    elif c.steady_offset is not None:
        gap = c.steady_offset.total_seconds() / 60
        out.append(f'{other_name} runs the same schedule about {fmt_utils.fmt_gap_words(gap)} '
                   f'{"later" if gap > 0 else "earlier"}: {c.moved:,} of '
                   f'{counted(c.compared, "program")} match that way.')
    elif c.verdict in (CMP_MOSTLY, CMP_SHIFTED):
        out.append(f'{c.same:,} of {counted(c.compared, "program")} match.')
    else:
        raise ValueError(f'unknown comparison verdict {c.verdict!r}')
    if c.renamed and c.verdict != CMP_NO_OVERLAP and c.steady_offset is None:
        out.append(f'{counted(c.renamed, "program")} of those '
                   f'{plural(c.renamed, "matches", "match")} under a different name: an '
                   'episode title used as the title, extra words, or another spelling.')
    if c.moved and c.steady_offset is None:
        move = c.largest_move.total_seconds()
        out.append(f'{counted(c.moved, "program")} {"starts" if c.moved == 1 else "start"} '
                   f'at a different time in {other_name}, by up to '
                   f'{fmt_utils.fmt_duration(abs(move))}.')
    parts = []
    if c.different:
        parts.append(f'{c.different:,} with a different program in the same slot')
    if c.only_active:
        parts.append(f'{c.only_active:,} only in {active_name}')
    if c.only_other:
        parts.append(f'{c.only_other:,} only in {other_name}')
    if parts and c.verdict != CMP_NO_OVERLAP:
        out.append('Not matched: ' + ', '.join(parts) + '.')
    if c.until is not None and c.verdict != CMP_NO_OVERLAP:
        out.append(f'Compared until {until_text}, where the shorter of the two ends.')
    for n, name in ((c.doubled_active, active_name), (c.doubled_other, other_name)):
        if n:
            out.append(f'{name} lists this channel twice at {counted(n, "time")} - its file '
                       'gives two programs the same start time.')
    for n, name in ((c.placeholder_active, active_name), (c.placeholder_other, other_name)):
        if n:
            out.append(f"{name} lists only the channel's name at {counted(n, 'time')}, not a "
                       'program, so those are left out.')
    return out


def _difference_text(row, active_name: str, other_name: str) -> str:
    from ..epg_sources import (ROW_DIFFERENT, ROW_DOUBLED_ACTIVE, ROW_DOUBLED_OTHER,
                               ROW_MOVED, ROW_ONLY_ACTIVE, ROW_ONLY_OTHER, ROW_PLACEHOLDER_ACTIVE,
                               ROW_PLACEHOLDER_OTHER, ROW_SAME)
    if row.kind == ROW_SAME:
        same = 'Same, named differently' if row.renamed else 'Same'
        if row.active.described != row.other.described:
            return f'{same} - only {active_name if row.active.described else other_name} describes it'
        return same
    if row.kind == ROW_MOVED:
        gap = (row.other.start - row.active.start).total_seconds()
        return (f'Starts {fmt_utils.fmt_duration(abs(gap))} '
                f'{"later" if gap > 0 else "earlier"} in {other_name}')
    if row.kind == ROW_DIFFERENT:
        return 'Different program'
    if row.kind == ROW_ONLY_ACTIVE:
        return f'Only in {active_name}'
    if row.kind == ROW_ONLY_OTHER:
        return f'Only in {other_name}'
    if row.kind == ROW_DOUBLED_ACTIVE:
        return f'Listed twice in {active_name}'
    if row.kind == ROW_DOUBLED_OTHER:
        return f'Listed twice in {other_name}'
    if row.kind == ROW_PLACEHOLDER_ACTIVE:
        return f"Only the channel's name in {active_name}"
    if row.kind == ROW_PLACEHOLDER_OTHER:
        return f"Only the channel's name in {other_name}"
    raise ValueError(f'unknown comparison row kind {row.kind!r}')


@channels_bp.route('/channels/<int:channel_id>/guide-compare')
def channel_guide_compare(channel_id):
    """One channel's guide beside what each other source its account reads says about it
    (DESIGN-epg-sources.md §4, §12; dev/changelog/1108). Read-only. A fixed number of
    queries whatever the listing count: the rows are compared in Python."""
    from ..database import EpgSource
    from ..epg_sources import first_sources_of
    from ..epg_sources import (ROW_DOUBLED_ACTIVE, ROW_DOUBLED_OTHER, ROW_PLACEHOLDER_ACTIVE,
                               ROW_PLACEHOLDER_OTHER, ROW_SAME, channel_source_comparisons)
    not_judged = (ROW_DOUBLED_ACTIVE, ROW_DOUBLED_OTHER, ROW_PLACEHOLDER_ACTIVE,
                  ROW_PLACEHOLDER_OTHER)
    from ..tz_utils import format_local, get_display_tz, is_24h, to_local
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        abort(404)
    active, comps = channel_source_comparisons(channel)
    first_source = first_sources_of([channel]).get(channel.id)
    active_source = db.session.get(EpgSource, first_source) if first_source else None
    pick = request.args.get('source', type=whole_number)
    chosen = next((c for c in comps if c.source.id == pick), comps[0] if comps else None)
    diff_only = request.args.get('diff') == '1'
    tz, h24 = get_display_tz(), is_24h()
    active_name = active_source.name if active_source else ''

    def when(dt):
        return format_local(dt, 'monthday_time', tz=tz, h24=h24)

    def cell(x):
        if x is None:
            return None
        return {'start': format_local(x.start, 'clock', tz=tz, h24=h24),
                'stop': format_local(x.stop, 'clock', tz=tz, h24=h24),
                'title': x.title, 'sub_title': x.sub_title,
                'description': (x.description or '').strip()}

    sources = [{'id': c.source.id, 'name': c.source.name, 'verdict': c.comparison.verdict,
                'offset': c.comparison.steady_offset is not None,
                'summary': _comparison_summary(c.comparison, active_name, c.source.name,
                                               when(c.comparison.until)),
                'until': when(c.last_stop)} for c in comps]
    days = []
    if chosen is not None:
        for row in chosen.comparison.rows:
            # A doubled row is the import listing a channel twice, which the summary names;
            # it is not a difference between the two guides. A pair named two ways is.
            if diff_only and (row.kind in (ROW_DOUBLED_ACTIVE, ROW_DOUBLED_OTHER) or (
                    row.kind == ROW_SAME and not row.renamed
                    and row.active.described == row.other.described)):
                continue
            label = to_local(row.start, tz).strftime('%A, %B %-d')
            if not days or days[-1]['label'] != label:
                days.append({'label': label, 'rows': []})
            days[-1]['rows'].append({
                'counted': row.counted,
                'outside': not row.counted and row.kind not in not_judged,
                'active': cell(row.active), 'other': cell(row.other),
                'difference': _difference_text(row, active_name, chosen.source.name)})
    return render_template(
        'channels/guide_compare.html', channel=channel, active_source=active_source,
        active_until=when(max(x.stop for x in active)) if active else None,
        sources=sources, chosen=chosen.source if chosen else None, days=days,
        diff_only=diff_only)
