"""The channel search's row payload: one dict per result row, every enrichment batched.

`app/channel_search.py` decides *which* channels a search returns; this decides *what is
said about each of them*. It is a separate module because the two answer different questions
and change for different reasons - a new column here is not a new predicate there - and
because the page route (phase B's first paint) and the JSON endpoint both need exactly this
payload, so it cannot live inside either one.

**The payload is the approved mockup's ten fields, in full, plus the three things the row
carries that are not columns** - the DUP badge, the KEPT badge and the "why" chip. All ten
fields ship batched together, not a minimal payload widened later (2026-07-30). Health, now
airing, status, account, category, stream id, EPG id, URL tail, groups and tags are the ten;
the picker in the UI hides them, it does not stop them being sent, because hiding a column is
a client-side preference and re-fetching a page to unhide one would be a round trip for data
the server already had in hand.

**Every enrichment is one query for the whole page, and that is a hard rule here rather than
a style preference** (CLAUDE.md "no hidden I/O in per-row loops"): a page is up to 500 rows
and the search is re-run on every keystroke, so a per-row lookup is 500 queries per
keystroke. `tests/test_scaling_pages.py::test_channel_search_api` is the guard - it fails if
the endpoint's query count moves at all between a small and a large seed.

**Measured on the production database 2026-07-30 (136,130 channels, warm, best of three) -
do not re-derive.** The whole payload for a 100-row page costs **75-84ms** on top of the
search itself, and it does not move with the page size (a 500-row page measured 367ms
end-to-end against 322ms for 100). Where that time goes:

| enrichment | q='' | q='espn' |
|---|---|---|
| tags | 69.5 ms | 66.8 ms |
| field hits ("why") | - | 5.7 ms |
| lifecycle (2 queries) | 2.1 ms | 2.6 ms |
| now airing | 0.9 ms | 0.9 ms |
| groups | 0.8 ms | 0.8 ms |
| duplicate clusters | 0.0 ms | 0.0 ms |

**The tag matrix is all of it, and it is the one that scales with something the user
controls** - not the row count, but how many tag patterns exist (three today). A tag is a set
of literal patterns matched against the channel name AND against what it is airing, so each
one is an FTS query against both indexes, and a pattern matching thousands of channels costs
tens of ms (13-132ms measured per pattern in the facet, dev/changelog/396). The lever if it
ever bites is the one the engine's own TAG FACET note names - memoize the per-tag channel-id
sets against the search-index watermark - **not** re-implementing pattern matching in Python
over the page's rows. That would be cheaper and would put "what a tag means" in two places,
which is how the badge and the facet end up disagreeing.

What is deliberately NOT here:

* **Formatting.** Numbers, dates and byte counts go out as values, not as strings, except
  where the string *is* the datum (the lifecycle date the badge reads). The page formats;
  `static/js/util.js` already has the formatters.
* **Truncation.** The URL goes out whole (masked) and the page decides how much of the tail
  to draw - the mockup's own column does exactly that, and a server-side ellipsis would put
  the tooltip's full value out of reach.
**The airing grain reuses every one of those enrichments, batched over the page's DISTINCT
channel ids.** A page of 100 showings is routinely 20 channels, so asking the channel
questions once per channel rather than once per row is both cheaper and the only way the two
grains can agree about a channel. What it adds is per-showing: the times, the program text,
and the recording state the Record button draws its five states from.
"""
import logging
from dataclasses import replace
from datetime import datetime

from sqlalchemy import and_, case, select
from sqlalchemy.orm import selectinload

from . import db, duplicate_streams, health_bands
from .channel_search import (FIELDS, GRAIN_AIRINGS, GRAIN_CHANNELS,
                             HEALTH_UNTESTED, SearchStateError, UncarriedChannel,
                             field_hit_predicate, include_terms,
                             lists_provider_channels, mark_labels, matching_programs,
                             tag_hit_predicate)
from .logo_cache import provider_channel_logo_url, resolve_logo_url
from .provider_channels import lead_rows
from .database import (Channel, ChannelGroup, ChannelGroupMember, EPGEntry,
                       ProviderChannel, Recording, LINEUP_PLACE_HIDDEN,
                       REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
                       REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING,
                       REC_STATUS_COMPLETED,
                       REC_STATUS_ABORTED, REC_STATUS_FAILED)
from .fmt_utils import initials, iso_seconds_or_none
from .recording_match import build_rec_indexes, candidate_recs, match_recording
from .recording_story import partial_note, stopped_early_note
from .url_utils import mask_creds

log = logging.getLogger(__name__)

#: What a row IS. Sent on every row of the channel grain, because a page can now hold two
#: kinds and a renderer that has to infer the kind from which keys are present is one payload
#: change away from drawing a group as a channel.
CHANNEL_ROW = 'channel'
GROUP_ROW = 'group'
#: A channel a lineup names that no account has a row for. Its `id` is a provider channel's.
UNCARRIED_ROW = 'uncarried'



def build_rows(result, state, ctx) -> list:
    """The result's rows as JSON-ready dicts. One entry point, dispatched on the grain."""
    if state.grain == GRAIN_CHANNELS:
        return _channel_rows(result, state, ctx)
    if state.grain == GRAIN_AIRINGS:
        return _airing_rows(result, state, ctx)
    raise SearchStateError(f'no row builder for result grain {state.grain!r}')


def _channel_rows(result, state, ctx) -> list:
    rows = list(result.rows)
    if not rows:
        return []
    # A page can hold two row kinds since dev/changelog/811. They are enriched separately -
    # a group has no account, no stream and no duplicate cluster, and asking the channel
    # questions about one would answer them with `--` at best - and re-interleaved at the
    # end in the order the engine merged them.
    def kind(row):
        if isinstance(row, ChannelGroup):
            return GROUP_ROW
        return UNCARRIED_ROW if isinstance(row, UncarriedChannel) else CHANNEL_ROW

    kinds = [kind(r) for r in rows]
    if all(k == CHANNEL_ROW for k in kinds):
        return _plain_channel_rows(rows, result, state, ctx)
    of = lambda wanted: [r for r, k in zip(rows, kinds) if k == wanted]  # noqa: E731
    payloads = (build_group_rows(of(GROUP_ROW), ctx)
                + build_uncarried_rows(of(UNCARRIED_ROW), state, ctx)
                + _plain_channel_rows(of(CHANNEL_ROW), result, state, ctx))
    by_id = {(p['kind'], p['id']): p for p in payloads}
    return [by_id[(k, r.id)] for r, k in zip(rows, kinds)]


def _plain_channel_rows(rows, result, state, ctx) -> list:
    if not rows:
        return []
    ids = [r.id for r in rows]

    hits = _field_hits(ids, state, ctx)
    programs = matching_programs(ids, state, ctx) if hits else {}
    airing = _now_airing(ids)
    groups, guide_via = _groups_by_channel(ids)
    tags = _tags_by_channel(ids, ctx)
    lifecycle = _lifecycle(rows, ctx)
    streams = _streams(rows, state, ctx)
    # Hoisted: banding a score is per-row work, resolving the bands is per-request.
    bands = health_bands.resolve_bands(ctx.cfg)

    out = []
    for ch in rows:
        account = ctx.accounts_by_id.get(ch.account_id)
        state_name, since = lifecycle.get(ch.id, (None, None))
        why = _why(ch.id, hits, programs, state)
        stream = streams.get(ch.id)
        # A channel a lineup names is shown under that name and logo; its accounts' own
        # names for it are on `stream.also` (DESIGN-provider-lineups.md 7.1).
        named = _lineup_of(streams, ch)
        name = named.get('name') or ch.name
        out.append({
            'kind': CHANNEL_ROW,
            'id': ch.id,
            'name': name,
            # The row leads with the channel's logo on its light tile, its initials when it
            # has none (design/standard.md 4.22, dev/changelog/2003).
            'logo_url': resolve_logo_url(ch, named.get('logo_url')),
            'initials': initials(name),
            'notes': ch.notes or '',
            'in_guide': bool(ch.in_guide),
            # Only ever true on a search that ticked "Show hidden channels", so the row
            # is here because the user asked to see it - and it has to say why it is unusual
            # rather than looking like every other row. `hidden_deferred` is the other half:
            # something wants this channel hidden and its guide row or group membership is
            # what is still keeping it here.
            'hidden': bool(ch.hidden),
            'hidden_deferred': bool(ch.hidden_deferred),
            # The lineups list its channel only through entries a hide rule hides, which
            # hides it from every list though the row's own `hidden` is not set
            # (DESIGN-provider-lineups.md 3.3).
            'hidden_in_lineups': ch.lineup_place == LINEUP_PLACE_HIDDEN,
            'category': _shown_category(streams, ch) or '',
            'stream_id': ch.stream_id,
            'epg_channel_id': ch.epg_channel_id or '',
            # Masked, always. A stream URL is an unknown-provenance URL that routinely
            # carries the account's credentials in its path (DESIGN-secrets.md §4.2), and
            # this one is bound for a JSON response that any browser tab can read.
            'stream_url': mask_creds(ch.stream_url or ''),
            'health': _health(ch),
            'health_band': _health_band(ch, bands),
            'account': _account(account),
            'airing': airing.get(ch.id),
            'lifecycle': state_name,
            # Pre-formatted, unlike every other date here, because it is a badge label
            # ("Missing 2026-07-14") rather than a value the page does arithmetic on.
            'lifecycle_date': since.strftime('%Y-%m-%d') if since else '',
            'not_normalized': (not ch.url_normalizable
                               and ch.account_id in ctx.normalizing_account_ids),
            'groups': groups.get(ch.id, []),
            # The in-guide subset of `groups`, not a different question asked twice: the
            # badge names WHICH group puts this channel's listings in the guide, which
            # `in_guide` (its own row, and nothing else since dev/changelog/751) cannot say.
            'guide_via': guide_via.get(ch.id, []),
            'tags': tags.get(ch.id, []),
            # The provider channel this row is: its carriers, its other names and categories
            # and whether any subscription lists it now. None where the search lists every
            # account's row for itself (channel_search.lists_provider_channels()).
            'stream': stream,
            'why': why,
        })
    return out


def _lineup_of(streams: dict, ch) -> dict:
    """What a lineup names this row's channel ({name, logo_url, lineup}), {} when none does."""
    return (streams.get(ch.id) or {}).get('lineup') or {}


def _shown_category(streams: dict, ch):
    """The one category a row leads with: the first its lineup lists it in when a lineup
    names it, else its own account's."""
    if _lineup_of(streams, ch):
        return next(iter((streams.get(ch.id) or {}).get('categories') or ()), '')
    return ch.category_name


def _streams(rows, state, ctx) -> dict:
    """{row id: {carriers, also, categories, carried, matched_as}} for a page whose rows are
    provider channels, or showings on them (`rows` is then each showing's channel row); {}
    for one that lists every account's row.

    `carriers` is every account's row of the stream, the row on the page first. `also` is the
    names the other carriers give it that differ from the row's, and `categories` every
    category any carrier files it under, the row's own first. `carried` is the stored answer
    to "does any subscription list it now" (ProviderChannel.carried); a row the fold has not
    reached yet was seen by a sync a moment ago and is carried. `matched_as` names the
    carrier whose NAME matched the typed text when the row's own name did not, so a row
    found under another account's name says so.

    While a lineup is enabled (DESIGN-provider-lineups.md 7.1, 7.2) the payload also says
    what the lineups call the channel: `lineup` ({name, logo_url, lineup}, the name and logo
    the row is shown under, None when no lineup names it), `categories` as the categories
    its listings put it in when one does (`lineup_categories` says which lineup each is),
    the listings' other names and the lead's own name on `also`, and `in_lineup`: False for
    a channel no lineup lists on an owner that has one, the row's "not in a lineup".

    Two queries for the page, a third when something was typed, and two more while a lineup
    is enabled.
    """
    if not (lists_provider_channels(state, ctx) or state.grain == GRAIN_AIRINGS):
        return {}
    by_stream = {r.provider_channel_id: r for r in rows if r.provider_channel_id is not None}
    stream_ids = sorted(by_stream)
    members = (db.session.query(Channel.id, Channel.provider_channel_id, Channel.account_id,
                                Channel.name, Channel.category_name, Channel.hidden,
                                duplicate_streams.missing_expr(ctx.cfg).label('missing'))
               .filter(Channel.provider_channel_id.in_(stream_ids))
               .order_by(Channel.id).all())
    carried = dict(db.session.query(ProviderChannel.id, ProviderChannel.carried)
                   .filter(ProviderChannel.id.in_(stream_ids)).all())
    # By NAME only: the mark says "also listed as", so a carrier that matched on what it is
    # airing or on its category is not a name the search found.
    matched = None
    # Asked as the channel grain asks it, of each carrier's own row: the airing grain's form
    # of the predicate reads the showing, which this statement does not have.
    by_name = (field_hit_predicate('name', replace(state, grain=GRAIN_CHANNELS), ctx)
               if 'name' in state.fields else None)
    if by_name is not None:
        matched = {row[0] for row in db.session.execute(
            select(Channel.id).where(and_(Channel.provider_channel_id.in_(stream_ids), by_name)))}

    listed, listing_hits = {}, None
    if ctx.list_rules.any_lineup:
        from . import provider_lineups
        listed = provider_lineups.shown(stream_ids)
        if matched is not None:
            listing_hits = _listing_names_matched(stream_ids, state)

    by_row = {}
    for member in members:
        by_row.setdefault(by_stream[member.provider_channel_id].id, []).append(member)

    def carrier(row_id, account_id, name, category, hidden, missing):
        return {'id': row_id, 'account': _account(ctx.accounts_by_id.get(account_id)),
                'name': name or '', 'category': category or '',
                'hidden': bool(hidden), 'missing': bool(missing)}

    out = {}
    for row in rows:
        own = [m for m in by_row.get(row.id, []) if m.id == row.id]
        others = [m for m in by_row.get(row.id, []) if m.id != row.id]
        if own:
            lead = carrier(*[own[0][i] for i in (0, 2, 3, 4, 5, 6)])
        else:
            # Not yet given a provider channel: the row is its stream's only known carrier.
            lead = carrier(row.id, row.account_id, row.name, row.category_name, row.hidden, False)
        carriers = [lead] + [carrier(m.id, m.account_id, m.name, m.category_name, m.hidden,
                                     m.missing) for m in others]
        place = listed.get(row.provider_channel_id)
        named = place if place and place['name'] else None
        shown_name = named['name'] if named else (row.name or '')
        seen_names = {shown_name.casefold()}
        also = []
        for listing in (place or {}).get('listings', ()):
            if listing['name'] and listing['name'].casefold() not in seen_names:
                seen_names.add(listing['name'].casefold())
                also.append({'name': listing['name'], 'account': None,
                             'lineup': listing['lineup']})
        # The lead's own name is one of the other names once a lineup names the channel.
        for c in (carriers if named else carriers[1:]):
            if c['name'] and c['name'].casefold() not in seen_names:
                seen_names.add(c['name'].casefold())
                also.append({'name': c['name'], 'account': c['account']})
        categories = list(dict.fromkeys(c['category'] for c in carriers if c['category']))
        lineup_categories = {}
        if named:
            for listing in place['listings']:
                if listing['category']:
                    lineup_categories.setdefault(listing['category'], listing['lineup'])
            categories = list(lineup_categories)
        matched_as = None
        if matched is not None and named:
            # The name the row is shown under is the lineup's. When the typed text matched
            # it there is nothing to explain; another listing's name comes before an
            # account's own.
            if shown_name.casefold() not in (listing_hits or {}).get(
                    row.provider_channel_id, ()):
                matched_as = _matched_listing(listing_hits, row.provider_channel_id,
                                              shown_name, place['listings'])
                if matched_as is None:
                    hit = next((c for c in carriers if c['id'] in matched), None)
                    if hit is not None:
                        matched_as = {'name': hit['name'], 'account': hit['account']}
        elif matched is not None and row.id not in matched:
            hit = next((c for c in carriers[1:] if c['id'] in matched), None)
            if hit is not None:
                matched_as = {'name': hit['name'], 'account': hit['account']}
        in_lineup = None
        if row.account_id in ctx.list_rules.lineup_account_ids:
            in_lineup = place is not None
        out[row.id] = {
            'carriers': carriers,
            'also': also,
            'categories': categories,
            'carried': bool(carried.get(row.provider_channel_id, True)),
            'matched_as': matched_as,
            'lineup': ({'name': named['name'], 'logo_url': named['logo_url'],
                        'lineup': named['lineup']} if named else None),
            'lineup_categories': lineup_categories,
            'in_lineup': in_lineup,
        }
    return out



# ---------------------------------------------------------------------------
# The group row
# ---------------------------------------------------------------------------

#: Why each channel-only column reads `--` on a group row. The reason ships with the row
#: rather than being worded in the page, because it is a fact about the data model and the
#: two widths word everything else differently (DESIGN-group-search-rows.md §5.2: the action
#: set and the empty cells fall out of the row by subtraction, and each one says why).
GROUP_NO_VALUE = {
    'account': 'A merged channel has no account of its own - its channels can come from different '
               'providers.',
    'category': "A merged channel has no category of its own - its channels come from different "
                "provider categories.",
    'sid': 'A merged channel has no stream of its own. Each channel has one, and which of them serves '
           'a recording is decided at record start.',
    'tvg': 'A merged channel has no EPG id of its own - its listings are its channels\'.',
    'url': 'A merged channel has no stream URL of its own. Each channel has one, and which of them '
           'serves a recording is decided at record start.',
    'groups': 'A merged channel cannot be in another merged channel.',
    # No `status` entry: the Status COLUMN is gone from both grains (dev/changelog/860), and
    # its badges are drawn from the row itself rather than from a track a group row would
    # have to fill. A group carries none of them, which is now simply an empty badge line.
    'tags': 'Tags are matched against a channel name and what it is airing. A merged channel carries '
            "its channels'.",
}


def build_group_rows(groups, ctx) -> list:
    """One dict per group row, every enrichment batched over the whole page.

    §5.2's fourth rule, and the reason `tests/test_scaling_pages.py` gets a case for this:
    **a group row must not resolve its serving member per row.** Member counts, the
    recording-enabled counts, the serving member and its now-airing program are all
    batch-fetchable, and fetched per row they reintroduce exactly the defect class that file
    guards. Three statements for the whole page, however many groups are on it:

    * the memberships and their channels, eager-loaded by `matching_groups()` itself;
    * the latest health check per member channel, which is what the format lock reads;
    * what the serving members are airing right now.

    The serving member is picked by the SAME rule the TV Guide row and the recorder use -
    format lock filters, health score ranks - through the one helper that spells it,
    `channel_groups.serving_member()` (dev/changelog/753, dev/changelog/904). A row that
    named a different member than a recording would open is a row that lies about what
    clicking Record does.
    """
    from .channel_groups import (blocked_account_ids_now, channel_counts, format_label,
                                 serving_member)
    from .test_lookup import latest_tests_by_channel
    if not groups:
        return []

    member_ids = [m.channel_id for g in groups for m in g.memberships]
    latest = latest_tests_by_channel(member_ids)
    bands = health_bands.resolve_bands(ctx.cfg)

    blocked = blocked_account_ids_now()
    serving_by_group = {}
    for group in groups:
        serving_by_group[group.id] = serving_member(group, latest,
                                                    blocked_account_ids=blocked).member

    airing = _now_airing([s.id for s in serving_by_group.values() if s is not None])

    # Counted in channels, one query for the page: a provider stream once, however many
    # accounts' rows of it a group holds (dev/changelog/1893).
    counts = channel_counts(g.id for g in groups)
    # The serving channel's logo is its lineup's where a lineup names it, as on its own row.
    from . import provider_lineups
    lineup_names = provider_lineups.named(
        s.provider_channel_id for s in serving_by_group.values() if s is not None)

    out = []
    for group in groups:
        serving = serving_by_group.get(group.id)
        locked = group.locked_format_key
        out.append({
            'kind': GROUP_ROW,
            'id': group.id,
            'name': group.name,
            # A group has no logo of its own: its tile shows the logo of the channel it would
            # record from, the one `serving` names (dev/changelog/2003).
            'logo_url': (resolve_logo_url(
                serving, (lineup_names.get(serving.provider_channel_id) or (None, None))[1])
                if serving is not None else ''),
            'initials': initials(group.name),
            # A group holds a guide row of its own; that is the whole point of the column,
            # and it is NOT `Channel.in_guide` wearing the same name (dev/changelog/751).
            'in_guide': bool(group.in_guide),
            'member_count': counts[group.id].channels,
            'recording_member_count': counts[group.id].recording,
            'health': None if group.health_score is None else round(group.health_score, 1),
            'health_band': (HEALTH_UNTESTED if group.health_score is None
                            else health_bands.band_for(group.health_score, bands)),
            'format_strategy': group.format_strategy,
            # Named only when the lock is actually pinned. A strategy that follows the data
            # has no lock to show, and showing the last one it derived would read as a
            # setting the user made (dev/changelog/762).
            'format_label': format_label(locked) if locked else '',
            # Not a recording source at all, so the row offers no Record and says why rather
            # than drawing a dead button (DESIGN-channel-groups-model.md DECIDED 2). The one
            # definition of "records": a member has Recording on - never the strategy
            # (channel_groups.participation_is_recording, dev/changelog/1077).
            'check_only': counts[group.id].recording == 0,
            'serving': None if serving is None else {'id': serving.id, 'name': serving.name},
            # Read from the serving member, because that is the feed this row would open.
            'airing': None if serving is None else airing.get(serving.id),
            'no_value': GROUP_NO_VALUE,
        })
    return out


# ---------------------------------------------------------------------------
# The row of a channel no account has a row for
# ---------------------------------------------------------------------------

#: Why each column a channel with no row cannot answer is empty. Sent with the row, like a
#: group's, so the page never has to guess whether `--` is a missing value or a reason.
UNCARRIED_NO_VALUE = {
    'account': 'None of your accounts lists this channel.',
    'sid': 'A lineup names this channel. None of your accounts lists a stream for '
           'it right now.',
    'tvg': 'Its guide id is the lineup\'s own, shown on the channel\'s page.',
    'url': 'None of your accounts lists this channel, so there is no stream '
           'address to open.',
    'health': 'Never tested: nothing opens a channel none of your accounts lists.',
    'tags': 'Tags are matched against a channel one of your accounts lists.',
}


def build_uncarried_rows(channels, state, ctx) -> list:
    """The payloads of the channels no account has a row for (channel_search.
    uncarried_channels()): the name, logo and categories its lineups give it, its other
    listed names, and the groups it is a member of; for one listed only on hidden lines,
    those lines' own. Four queries for the page and a fifth with a hidden one on it, none
    for no channels."""
    if not channels:
        return []
    from . import provider_lineups
    from .database import Provider
    ids = [c.id for c in channels]
    listed = provider_lineups.shown(ids)
    hidden = provider_lineups.hidden_only(c.id for c in channels if c.hidden_in_lineups)
    providers = dict(db.session.query(Provider.id, Provider.name).filter(
        Provider.id.in_(sorted({c.provider_id for c in channels if c.provider_id}))).all())
    groups = {}
    for pc_id, gid, name in (
            db.session.query(ChannelGroupMember.provider_channel_id, ChannelGroup.id,
                             ChannelGroup.name)
            .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
            .filter(ChannelGroupMember.provider_channel_id.in_(ids))
            .order_by(ChannelGroup.name, ChannelGroup.id)):
        groups.setdefault(pc_id, []).append({'id': gid, 'name': name})
    matched = _listing_names_matched(ids, state)
    out = []
    for c in channels:
        place = (hidden.get(c.id) if c.hidden_in_lineups else listed.get(c.id)) \
            or {'listings': [], 'lineup': None}
        name = c.name or ''
        also, seen = [], {name.casefold()}
        categories = {}
        for listing in place['listings']:
            if listing['category']:
                categories.setdefault(listing['category'], listing['lineup'])
            if listing['name'] and listing['name'].casefold() not in seen:
                seen.add(listing['name'].casefold())
                also.append({'name': listing['name'], 'account': None,
                             'lineup': listing['lineup']})
        out.append({
            'kind': UNCARRIED_ROW,
            'id': c.id,
            'name': name,
            'logo_url': provider_channel_logo_url(c.id, c.logo_url),
            'initials': initials(name),
            'notes': c.notes or '',
            'hidden_in_lineups': c.hidden_in_lineups,
            'category': next(iter(categories), ''),
            'provider': ({'id': c.provider_id, 'name': providers.get(c.provider_id) or ''}
                         if c.provider_id else None),
            'groups': groups.get(c.id, []),
            'stream': {
                'carriers': [],
                'also': also,
                'categories': list(categories),
                'carried': False,
                'matched_as': _matched_listing(matched, c.id, name, place['listings']),
                'lineup': {'name': name, 'logo_url': c.logo_url, 'lineup': place['lineup']},
                'lineup_categories': categories,
                'in_lineup': True,
            },
            'no_value': UNCARRIED_NO_VALUE,
        })
    return out


def _listing_names_matched(pc_ids, state):
    """{provider channel id: {listing name, casefolded}} for the listings of `pc_ids` whose
    NAME the typed text matched; None when nothing was typed or the name is not searched.
    One query."""
    from .channel_search import listing_name_hit
    from .database import ProviderLineupEntry
    from .provider_lineups import listings
    if 'name' not in state.fields or not pc_ids:
        return None
    hit = listing_name_hit(state)
    if hit is None:
        return None
    out = {}
    for pc_id, name in db.session.execute(
            listings(ProviderLineupEntry.provider_channel_id, ProviderLineupEntry.name)
            .where(ProviderLineupEntry.provider_channel_id.in_(list(pc_ids)), hit).distinct()):
        out.setdefault(pc_id, set()).add((name or '').casefold())
    return out


def _matched_listing(matched, pc_id, shown_name: str, listings):
    """The "also listed as" a row leads with: the first of its other listed names the typed
    text matched when the name it is shown under did not, as {name, account, lineup}; None
    when the shown name matched, nothing was typed, or no listing's name did."""
    if matched is None:
        return None
    names = matched.get(pc_id, ())
    if shown_name.casefold() in names:
        return None
    for listing in listings:
        if (listing['name'] or '').casefold() in names:
            return {'name': listing['name'], 'account': None, 'lineup': listing['lineup']}
    return None


# ---------------------------------------------------------------------------
# The airing grain
# ---------------------------------------------------------------------------

#: The five states the Record action can be in, per SHOWING and never per channel: the same
#: channel can have one airing recording, one scheduled and one neither, so a button reading a
#: channel-level flag would say the same wrong thing on all three rows. Sent as a value rather
#: than as a label - the page owns the wording, and both mockups word it differently by width.
REC_STATE_NONE = 'none'
REC_STATE_RECORDING = 'recording'
REC_STATE_SCHEDULED = 'scheduled'
REC_STATE_RECORDED = 'recorded'
REC_STATE_PAST = 'past'

#: Recording statuses that mean "this showing is spoken for": being captured or processed
#: (REC_LIVE) or finished (REC_DONE). SCHEDULED is the third spoken-for state, named on its
#: own. Public because auto-record rules ask the same question and must get the same answer
#: (app/auto_rules.py, DESIGN-autoschedule.md §3.4) - import these, never re-type them.
REC_LIVE = (REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
            REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING)
REC_DONE = (REC_STATUS_COMPLETED,)
REC_DEAD = (REC_STATUS_ABORTED, REC_STATUS_FAILED)


def _airing_rows(result, state, ctx) -> list:
    """One dict per showing: the program, the channel it is on, and what is recording it.

    Every channel-side value is the channel grain's own, batched over the page's DISTINCT
    channel ids - a page of 100 showings is routinely 20 channels, and asking the channel
    questions once per channel is both cheaper and the only way the two grains can agree
    about a channel.
    """
    entries = list(result.rows)
    if not entries:
        return []
    # A showing is its provider channel's (dev/changelog/2039), and the row it is shown on
    # is that channel's lead carrier: one read for the page.
    shown_on = lead_rows({e.provider_channel_id for e in entries})
    channels = list(shown_on.values())
    channel_ids = [c.id for c in channels]

    hits = _airing_field_hits(channel_ids, state, ctx)
    groups, guide_via = _groups_by_channel(channel_ids)
    # "Ever airs" here, unlike the channel grain: this badge is about the row's CHANNEL, and
    # the row itself is a showing that is usually not the one on now - see tag_hit_predicate.
    tags = _tags_by_channel(channel_ids, ctx, now_scoped=False)
    lifecycle = _lifecycle(channels, ctx)
    streams = _streams(channels, state, ctx)
    recordings = _recordings_for(entries, shown_on)
    stands_for = _airing_group_labels(result, ctx)
    namings = _filename_namings(channels, ctx)
    all_tags = list(ctx.tags)
    # Hoisted out of the row loop, not looked up inside it: the context already holds every
    # Tag, so the renderer below never needs to ask the database for one.
    tags_by_name = {t.name: t for t in all_tags}
    # Hoisted for the same reason as on the channel grain: per-request, not per-row.
    bands = health_bands.resolve_bands(ctx.cfg)

    out = []
    for entry in entries:
        ch = shown_on.get(entry.provider_channel_id)
        if ch is None:
            # The join that produced this row guarantees the channel exists, so this is
            # unreachable rather than tolerated - but skipping beats an AttributeError in a
            # response, and the log line says a row went missing.
            log.warning('Airing %s has no channel row for provider channel %s; skipped',
                        entry.id, entry.provider_channel_id)
            continue
        account = ctx.accounts_by_id.get(ch.account_id)
        state_name, since = lifecycle.get(ch.id, (None, None))
        rec = recordings.get(entry.id)
        suggested, sports_template = _suggested_naming(ch, entry, namings[ch.id],
                                                       tags_by_name, ctx.display_tz)
        out.append({
            'id': entry.id,
            'title': entry.title or '',
            'sub_title': entry.sub_title or '',
            'description': entry.description or '',
            # The PROGRAM's category, not the channel's - they are different facts and the
            # airing row draws the channel's in its own column.
            'program_category': entry.category or '',
            'rating': entry.rating or '',
            'guide_marks': mark_labels(entry),
            # Naive-UTC ISO, the shape every other JSON surface in this app sends; the page
            # converts to the display timezone.
            'start_time': iso_seconds_or_none(entry.start_time),
            'stop_time': iso_seconds_or_none(entry.stop_time),
            'on_now': bool(entry.start_time and entry.stop_time
                           and entry.start_time <= ctx.now < entry.stop_time),
            'ended': bool(entry.stop_time and entry.stop_time <= ctx.now),
            'record_state': _record_state(entry, rec, ctx),
            'recording': None if rec is None else {
                'id': rec.id,
                'status': rec.status,
                'start_time': iso_seconds_or_none(rec.start_time),
                'stop_time': iso_seconds_or_none(rec.stop_time),
                # Why a finished recording is not the whole showing, or None - the badge
                # says Partial rather than Recorded then, as the guide does
                # (dev/changelog/1270).
                'partial': partial_note(rec),
                # The user's own Stop as the whole reason, said without the amber mark
                # (dev/changelog/1287).
                'stopped': stopped_early_note(rec),
            },
            # Rendered here rather than on the page: the template can come from the channel's
            # default profile and the {tag:...} tokens resolve against Tag rows, neither of
            # which the browser has. It is what the Schedule Recording modal opens prefilled
            # with, so leaving it out would cost a round trip per Record click.
            'suggested_name': suggested,
            'matched_tags': _matched_tags(all_tags, entry),
            # The group this showing STANDS FOR, or None. Present only while "Collapse
            # channel groups" is on: that option is what makes this one row the group's row
            # rather than one member's among several identical ones, so labelling it as the
            # group without it would name a group the sibling rows are equally part of. Same
            # payload shape the channel grain's own group rows carry, so one renderer draws
            # the Group pill, the stacked tile and the accent edge in both places.
            'group': stands_for.get(entry.id),
            'channel': {
                'id': ch.id,
                # Under the name, logo and first category a lineup gives the channel, as on
                # a channel row.
                'name': _lineup_of(streams, ch).get('name') or ch.name,
                'in_guide': bool(ch.in_guide),
                'hidden': bool(ch.hidden),
                'hidden_deferred': bool(ch.hidden_deferred),
                'category': (_shown_category(streams, ch) or ''),
                'stream_id': ch.stream_id,
                'epg_channel_id': ch.epg_channel_id or '',
                # Masked for the same reason it is on the channel grain: a stream URL
                # routinely carries the account's credentials in its path.
                'stream_url': mask_creds(ch.stream_url or ''),
                'health': _health(ch),
                'health_band': _health_band(ch, bands),
                'account': _account(account),
                'lifecycle': state_name,
                'lifecycle_date': since.strftime('%Y-%m-%d') if since else '',
                'not_normalized': (not ch.url_normalizable
                                   and ch.account_id in ctx.normalizing_account_ids),
                'groups': groups.get(ch.id, []),
                'guide_via': guide_via.get(ch.id, []),
                'tags': tags.get(ch.id, []),
                # The provider channel the showing is on: every account that carries it, its
                # other names and categories, as on a channel row (`_streams()`).
                'stream': streams.get(ch.id),
                'default_profile_id': ch.default_profile_id,
                'logo_url': resolve_logo_url(ch, _lineup_of(streams, ch).get('logo_url')),
                'initials': initials(_lineup_of(streams, ch).get('name') or ch.name),
                'notes': ch.notes or '',
            },
            'why': _airing_why(ch.id, hits),
        })
        if sports_template is not None:
            # Only when the template has a {sports:...} field: the record dialog posts it back
            # so the join can fill those fields in (dev/changelog/1498).
            out[-1]['suggested_name_template'] = sports_template
    return out


def _airing_group_labels(result, ctx) -> dict:
    """{entry id: group payload} - which group each surviving showing is labelled as.

    The engine already decided which groups each row WON, using the collapse's own ranking
    rule (`channel_search.group_wins_by_entry`). What is left is presentation, and it is
    here for that reason: **which of several groups a row is named after.**

    A row can win in more than one group, and it gets exactly one name. The group whose row
    is in the TV Guide wins, then the larger group, then the lower id - "the guide is what
    this list mirrors" first, and a deterministic answer after that, because a row that
    changed its label between two identical searches would be worse than either choice.
    """
    wins = getattr(result, 'airing_group_ids', None)
    if not wins:
        return {}
    ids = sorted({gid for gids in wins.values() for gid in gids})
    from .channel_groups import member_eager_options
    groups = (ChannelGroup.query
              .options(*member_eager_options())
              .filter(ChannelGroup.id.in_(ids)).all())
    payloads = {p['id']: p for p in build_group_rows(groups, ctx)}
    by_id = {g.id: g for g in groups}

    out = {}
    for entry_id, group_ids in wins.items():
        known = [gid for gid in group_ids if gid in payloads]
        if known:
            out[entry_id] = payloads[label_group_id(known, by_id)]
    return out


def label_group_id(group_ids, groups_by_id):
    """Which of the groups a showing won it is labeled - and, for an auto-record rule,
    scheduled - as: the group in the TV Guide, then the larger, then the lower id.

    The one spelling of that rank. A rule schedules a row on the group the search page
    names it with (DESIGN-autoschedule.md §4.3), so the two must never be ranked apart.
    `groups_by_id` must carry each group's memberships loaded."""
    def rank(group_id):
        group = groups_by_id.get(group_id)
        if group is None:
            return (1, 0, group_id)
        return (0 if group.in_guide else 1, -len(group.memberships), group.id)
    return min(group_ids, key=rank)




def _record_state(entry, rec, ctx) -> str:
    """Which of the five Record states this showing is in.

    A live or scheduled recording outranks "ended": a showing that is being recorded right
    now has necessarily started, and the useful action there is Manage, not a dead button.
    """
    if rec is not None:
        if rec.status in REC_LIVE:
            return REC_STATE_RECORDING
        if rec.status in REC_DONE:
            return REC_STATE_RECORDED
        if rec.status not in REC_DEAD:
            return REC_STATE_SCHEDULED
    if entry.stop_time and entry.stop_time <= ctx.now:
        return REC_STATE_PAST
    return REC_STATE_NONE


def _airing_field_hits(channel_ids, state, ctx) -> dict:
    """{channel id: (field key, ...)} for the CHANNEL-side search fields only.

    The why chip is quieter on this grain by design: the program is the row, so a title or
    sub-title hit needs no explanation and only a channel-side hit is a surprise worth
    labelling. Restricting the query to channel-side fields is also what keeps it a single
    `SELECT ... FROM channels` - an EPG predicate on this grain is an expression over
    `epg_entries` and could not be evaluated there at all.
    """
    from .channel_search import SOURCE_CHANNEL
    if not include_terms(state):
        return {}
    keys, exprs = [], []
    for field in FIELDS:
        if field.key not in state.fields or field.source != SOURCE_CHANNEL:
            continue
        # Asked as the channel grain asks it, of the row the showing is shown on: this
        # grain's own form of the predicate reads the showing (channel_search._on_any_carrier()),
        # which a statement over `channels` alone does not have. A showing found under
        # another account's name says so through its `stream` payload instead.
        predicate = field_hit_predicate(field.key, replace(state, grain=GRAIN_CHANNELS), ctx)
        if predicate is None:
            continue
        keys.append(field.key)
        exprs.append(case((predicate, 1), else_=0))
    if not keys:
        return {}

    out = {}
    for row in db.session.execute(select(Channel.id, *exprs).where(Channel.id.in_(channel_ids))):
        out[row[0]] = tuple(key for key, flag in zip(keys, row[1:]) if flag)
    return out


def _airing_why(channel_id, hits):
    matched = hits.get(channel_id)
    if not matched:
        return None
    field = next((f for f in FIELDS if f.key in matched), None)
    if field is None:
        return None
    return {'field': field.key, 'label': field.label, 'source': field.source,
            'program': None}


def _recordings_for(entries, shown_on) -> dict:
    """{entry id: Recording} - one query for the page, matched exactly as the guide does.

    The window is the page's own span rather than "everything in the future", because this
    grain can show showings that have already ended and a finished recording of one of them is
    a real state the Record action draws (Re-record, not Record).

    Group-backed recordings are matched through the group a channel belongs to, which is why
    the membership map is read here: a recording created from a group carries `group_id` and
    no `channel_id`, so a channel-keyed lookup alone would miss every one of them and the row
    would offer to schedule a second recording of something already being recorded.
    """
    spans = [(e.start_time, e.stop_time) for e in entries if e.start_time and e.stop_time]
    if not spans:
        return {}
    window_start = min(s for s, _ in spans)
    window_stop = max(s for _, s in spans)

    # Segments come with them: partial_note() reads a finished recording's capture spans.
    candidates = Recording.query.options(selectinload(Recording.segments)).filter(
        Recording.stop_time >= window_start,
        Recording.start_time <= window_stop,
        Recording.status.notin_(REC_DEAD),
    ).all()
    if not candidates:
        return {}
    indexes = build_rec_indexes(candidates)

    # setdefault(...).append(...), not {channel: group}: a channel may belong to several
    # groups, and a dict would silently keep one of them.
    groups_by_channel = {}
    from .channel_groups import memberships_of_channels_q
    rows = (memberships_of_channels_q(ChannelGroup)
            .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
            .filter(Channel.id.in_([c.id for c in shown_on.values()])).all())
    for channel_id, group in rows:
        groups_by_channel.setdefault(channel_id, []).append(group)

    out = {}
    for entry in entries:
        ch = shown_on.get(entry.provider_channel_id)
        if ch is None or not entry.start_time or not entry.stop_time:
            continue
        recs = []
        for group in groups_by_channel.get(ch.id, []):
            recs += candidate_recs(indexes, ch, ch.stream_url or '', group)
        recs += candidate_recs(indexes, ch, ch.stream_url or '')
        match = match_recording(recs, entry.start_time, entry.stop_time)
        if match is not None:
            out[entry.id] = match
    return out


def _filename_namings(channels, ctx) -> dict:
    """{channel id: (template, tag_cleanup)} - resolved once per channel, never inside the
    row loop.

    No batching query is needed: `Channel.default_profile` is declared `lazy='joined'`
    (app/database.py), so the profile arrives with the channel. Resolved here anyway rather
    than in the loop, because "which naming" is a per-channel fact and a page has far more
    rows than channels.
    """
    from .accounts import effective_filename_naming
    return {c.id: effective_filename_naming(ctx.cfg, c) for c in channels}


def _suggested_naming(ch, entry, naming, tags_by_name, tz) -> tuple:
    """`naming` is the (template, tag_cleanup) pair from accounts.filename_naming_for().

    (name, sports_name_template): the suggested name, and the half-rendered template a
    recording created with that name keeps for the join, or None when the template has no
    {sports:...} field (accounts.split_sports_name(), dev/changelog/1498)."""
    from .accounts import render_filename_template, split_sports_name
    # tags_by_name is what keeps this out of the N+1 class: this runs once per showing, and
    # without a prefetched map the renderer would issue up to two Tag queries per row.
    # tests/test_scaling_pages.py is the guard (dev/changelog/441). tz is the same fix,
    # one call site over: without it the renderer calls get_display_tz() -> load_config()
    # per showing.
    template, tag_cleanup = naming
    return split_sports_name(template, render_filename_template(template, {
        'start_time': entry.start_time,
        'stop_time': entry.stop_time,
        'title': entry.title or ch.name,
        'sub_title': entry.sub_title or '',
        'description': entry.description or '',
        'channel_name': ch.name,
        'category': entry.category or '',
    }, tag_cleanup=tag_cleanup, tags_by_name=tags_by_name, tz=tz, keep_sports=True),
        entry.title or '')


def _matched_tags(tags, entry) -> list:
    """The tags this SHOWING's own text carries.

    Deliberately over the showing rather than over the channel: the channel's tags are in the
    row's `channel.tags`, and the two are different answers - a channel tagged Live because
    something on it is live is not the same as this program being the live one. Same helper
    the TV Guide's program cells use, so one tag means one thing everywhere.
    """
    from .accounts import tags_matching
    return tags_matching(tags, entry.title, entry.sub_title, entry.description)


# ---------------------------------------------------------------------------
# The enrichments - one query each, for the whole page
# ---------------------------------------------------------------------------

def _field_hits(ids, state, ctx) -> dict:
    """{channel id: (field key, ...)} - which of the active search fields each row matched.

    One query holding one boolean expression per active field, rather than the obvious
    per-field query: the expressions are the same ones the result set was built from, so
    asking them all at once about 100 known ids costs one statement and keeps the answer
    consistent with the search itself.
    """
    if not include_terms(state):
        return {}
    keys, exprs = [], []
    for field in FIELDS:
        if field.key not in state.fields:
            continue
        predicate = field_hit_predicate(field.key, state, ctx)
        if predicate is None:
            continue
        keys.append(field.key)
        exprs.append(case((predicate, 1), else_=0))
    if not keys:
        return {}

    query = select(Channel.id, *exprs).where(Channel.id.in_(ids))
    out = {}
    for row in db.session.execute(query):
        out[row[0]] = tuple(key for key, flag in zip(keys, row[1:]) if flag)
    return out


def _why(channel_id, hits, programs, state):
    """Which field earned this row, or None when the name did.

    The name winning silently is the point: the chip is there for a surprise ("this matched
    something it is AIRING"), so a row whose name matched needs no explanation. Fields are
    consulted in registry order so the answer does not depend on the order the caller
    happened to list them in.
    """
    matched = hits.get(channel_id)
    if not matched:
        return None
    if 'name' in state.fields and 'name' in matched:
        return None
    field = next((f for f in FIELDS if f.key in matched and f.key != 'name'), None)
    if field is None:
        return None

    program = programs.get(channel_id)
    return {
        'field': field.key,
        'label': field.label,
        'source': field.source,
        'program': None if program is None else {
            'title': program[0] or '',
            'sub_title': program[1] or '',
            'description': program[2] or '',
        },
    }


def _now_airing(ids) -> dict:
    """{channel id: {title, sub_title, start_time, stop_time}} for what is on right now.

    Straight off epg_entries rather than chan_prog: chan_prog is deduped, so it has no
    per-airing times to compare against the clock, and "now" is a time question. Asked by
    channel row and answered from each row's provider channel, whose guide it is.
    """
    now = datetime.utcnow()
    rows = (db.session.query(Channel.id, EPGEntry.title, EPGEntry.sub_title,
                             EPGEntry.start_time, EPGEntry.stop_time)
            .select_from(Channel)
            .join(EPGEntry, EPGEntry.provider_channel_id == Channel.provider_channel_id)
            .filter(Channel.id.in_(ids),
                    EPGEntry.start_time <= now, EPGEntry.stop_time > now)
            .order_by(Channel.id, EPGEntry.start_time).all())
    out = {}
    for channel_id, title, sub_title, start, stop in rows:
        out.setdefault(channel_id, {
            'title': title or '',
            'sub_title': sub_title or '',
            # Naive UTC ISO, the shape every other JSON surface in this app sends
            # (routes/guide.py::_program_dict) - the page converts for display.
            'start_time': start.strftime('%Y-%m-%dT%H:%M:%S') if start else None,
            'stop_time': stop.strftime('%Y-%m-%dT%H:%M:%S') if stop else None,
        })
    return out


def _groups_by_channel(ids) -> tuple:
    """({channel id: [{id, name}, ...]}, {channel id: [{id, name} for in-guide groups]}).

    Ordered by lowered name, matching the Channels hub's own membership badges, so the
    "first group" the column shows is the same group on both pages.

    The id rides along with the name because both of these render as CONTROLS - the Groups
    column's pill and the "In guide via CW" badge each open the group they name - and a
    name is not an address. Same shape as `tags` for the same reason (dev/changelog/860).

    The second map is the "In guide via FS1" badge's source, and it is built here rather
    than by a query of its own because `ChannelGroup.in_guide` is one more column on a join
    this already runs - a second query would be the per-page I/O the row builder exists to
    avoid. It answers the WIDER guide question the `f.other=guide` filter asks
    (`channel_groups.guide_scope_channel_ids()`): a member of an in-guide group has its
    listings on screen through that group's row even with its own flag off. Reading only
    `Channel.in_guide` is what made the filter and the badges disagree (dev/changelog/759).
    """
    from .channel_groups import memberships_of_channels_q
    rows = (memberships_of_channels_q(ChannelGroup.id, ChannelGroup.name, ChannelGroup.in_guide)
            .join(ChannelGroup, ChannelGroup.id == ChannelGroupMember.group_id)
            .filter(Channel.id.in_(ids))
            .order_by(db.func.lower(ChannelGroup.name)).all())
    out, via = {}, {}
    for channel_id, group_id, name, group_in_guide in rows:
        entry = {'id': group_id, 'name': name}
        out.setdefault(channel_id, []).append(entry)
        if group_in_guide:
            via.setdefault(channel_id, []).append(entry)
    return out, via


def _tags_by_channel(ids, ctx, now_scoped=True) -> dict:
    """{channel id: [{id, name, color}, ...]} - the tags each row carries.

    A tag is a set of literal patterns matched against the channel's name and against what it
    is airing, not a membership table, so this is one boolean expression per tag - the same
    expression the tag facet counts with. One query for the page regardless of how many tags
    exist: the cost scales with the tag vocabulary, which is a per-request constant, never
    with the number of rows.

    `now_scoped` must match what the FILTER on this grain means, or the page contradicts
    itself: a badge the user can see and a facet count they can click have to agree with the
    rows they produce. `tag_hit_predicate` carries the argument for why the two grains answer
    differently (dev/changelog/862).

    This is the expensive enrichment - 67-70ms of the payload's 75-84ms, measured. See the
    module docstring for why the answer is not to match the patterns in Python here.
    """
    if not ctx.tags or not ids:
        return {}
    exprs = [case((tag_hit_predicate(tag, ctx, now_scoped), 1), else_=0) for tag in ctx.tags]
    query = select(Channel.id, *exprs).where(Channel.id.in_(ids))
    out = {}
    for row in db.session.execute(query):
        carried = [{'id': tag.id, 'name': tag.name, 'color': tag.color}
                   for tag, flag in zip(ctx.tags, row[1:]) if flag]
        if carried:
            out[row[0]] = carried
    return out


def _lifecycle(rows, ctx) -> dict:
    from .accounts import lifecycle_states_for_channels
    return lifecycle_states_for_channels(rows, ctx.cfg, accounts_by_id=ctx.accounts_by_id)


# ---------------------------------------------------------------------------
# Per-row scalars
# ---------------------------------------------------------------------------

def _health(ch):
    """The score the badges show - observed plus the manual adjustment, as the engine's
    banding uses it. None means never tested, which is not the same as zero."""
    if ch.health_score is None:
        return None
    return ch.health_score + (ch.manual_health_adjustment or 0)


def _health_band(ch, bands) -> str:
    """`bands` is resolved once per request by the caller (health_bands.resolve_bands) -
    never re-resolved here, because this runs once per row."""
    if ch.health_score is None:
        return HEALTH_UNTESTED
    return health_bands.band_for(_health(ch), bands)


def _account(account) -> dict:
    if account is None:
        return {'id': None, 'name': '', 'color': ''}
    return {'id': account.id, 'name': account.name, 'color': account.color}
