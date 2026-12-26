import json
from datetime import datetime, timedelta

from flask import Blueprint, render_template, request, redirect, url_for, jsonify
from sqlalchemy.orm import selectinload

from ..json_numbers import whole_number
from .. import db
from ..database import (Account, Channel, ChannelGroup, EPGEntry, EpgSource,
                        Recording, RecordingProfile, Tag, SavedSearch,
                        UserPref,
                        REC_STATUS_ABORTED, REC_STATUS_FAILED)
from ..accounts import (normalize_url, render_filename_template, split_sports_name,
                        duplicates_within, lifecycle_states_for_channels,
                        transfer_keeper_problem,
                        # Moved beside render_filename_template so the channel search's
                        # airing grain can render a suggested name too (changelog 412).
                        effective_filename_naming as _effective_filename_naming,
                        default_profile_for, tags_matching as _matched_tags)
from ..channel_groups import (effective_score, rank_members, member_channels,
                              guide_row_targets, member_eager_options,
                              guide_listings_member, fill_listings, member_schedules,
                              serving_member, blocked_account_ids_now, channel_counts,
                              DEFAULT_FAILING_STREAK_THRESHOLD)
from ..epg_sources import (Listing, listing_agreement, keys_read, case_sensitive_matching,
                           placeholder_names,
                           AGREE_DOUBLED, AGREE_PAST, AGREE_REFERENCE, COMPARE_VERDICTS)
from .. import channel_answers, channel_hiding, check_owner, provider_lineups
from ..channel_search import mark_labels
from ..channel_successors import guide_rows_view
from ..fmt_utils import iso_seconds_or_none
from ..recording_story import partial_note, stopped_early_note
from ..config import load_config
from ..db_utils import chunked, retry_on_locked
from ..logo_cache import resolve_logo_url
# The three moved to app/recording_match.py so the channel search's airing grain can
# reach them without importing from a route module (dev/changelog/412). Aliased to
# their old private names rather than renamed at ~20 call sites in this file.
from ..recording_match import (build_rec_indexes as _build_rec_indexes,
                               candidate_recs as _candidate_recs,
                               match_recording as _match_recording)
from ..tz_utils import get_display_tz
from .channel_tests import _latest_tests_by_channel, ANY_JOB, guide_check_note
from .channels import _guide_conflicts, _parse_requested_ids, _BadRequestedIds
from .channel_groups import _next_guide_sort_order

guide_bp = Blueprint('guide', __name__)

# ── TV Guide Layout popover (DESIGN.md 12.3) ─────────────────────────────────
# Server-side per-user state, like the Columns popover and the section pickers - never
# localStorage (DESIGN.md 3.11). Desktop and mobile keep SEPARATE keys on purpose: a
# phone's field set must not reshape the desktop grid (12.3 as amended 2026-07-20).
GUIDE_LAYOUT_PREF_KEY = 'guide_layout_desktop'
GUIDE_LAYOUT_MOBILE_PREF_KEY = 'guide_layout_mobile'

# The single declaration of every Layout default. The template renders its checkboxes from
# this dict and the same dict is handed to guide.js as its initial state, so a checkbox's
# rendered `checked` attribute cannot drift from its JS default the way two independent
# declarations of one fact always eventually do (12.3's explicit warning). Guarded by
# tests/test_guide_layout_defaults.py.
#
# `collapse_gaps` is absent here because its default is the user's configured
# display.guide_collapse_gaps - see _guide_layout_defaults().
GUIDE_LAYOUT_FIELD_DEFAULTS = {
    'show_failed': False,   # "Include failed channels"
    'rec_status': True,
    'subtitle': True,
    'description': True,
    'start_time': False,
    'end_time': False,
    'duration': False,
    'tag_dots': True,
    'ch_resolution': True,
    'ch_fps': True,
    'ch_bitrate': True,
    'ch_audio': True,
}

# Layout state that is NOT a desktop popover checkbox, so it is deliberately kept out of the
# dict above (which tests/test_guide_layout_defaults.py pins one-to-one against the rendered
# checkboxes). Sort persists on both breakpoints - desktop drives it from the channel-column
# header menu (12.4), mobile from the Layout sheet (13.6/13.7), but the stored fact is the
# same one. `ch_logo_only` and `field_order` are mobile-only controls (13.5/13.6); they are
# read on both keys because a per-breakpoint defaults dict would be a second partition to
# keep in step for no gain - desktop simply never writes them.
GUIDE_LAYOUT_EXTRA_DEFAULTS = {
    'sort_key': 'guide',
    'sort_reversed': False,
    'ch_logo_only': False,
}

# Mirrors guide.js's SORT_KEYS (12.4 as amended). Only used to reject a stored sort key that
# no longer exists - a pref naming a retired key would otherwise sort by nothing, silently.
GUIDE_SORT_KEYS = ('guide', 'name', 'health')

# 13.9: the mobile program cell's fields render in the user's own order, so the order is
# itself stored state rather than the fixed 12.5 sequence desktop uses. `title` is in the
# list because it is orderable even though it can never be switched off. `time` is the one
# composite - it is the start/end/duration line that the three Time booleans feed.
GUIDE_CELL_FIELDS = ['rec_status', 'title', 'subtitle', 'time', 'tag_dots']

# 13.9's "detailed" default preset, and its one hard rule: a description never renders in a
# mobile grid cell (it lives in the record modal the cell opens), so mobile's default is off
# and guide.js refuses to emit it at phone widths regardless of what the stored pref says.
GUIDE_LAYOUT_MOBILE_OVERRIDES = {
    'start_time': True,
    'description': False,
}


def _guide_layout_defaults(cfg, mobile=False):
    """Layout defaults, with collapse-gaps seeded from config.

    display.guide_collapse_gaps stays the *initial* default (it is a shipped Settings field
    and the guide's behaviour before Layout existed); once the user touches the Layout
    popover, the stored pref wins for every field including this one. One precedence rule,
    one live source of truth - the Settings help text says so.
    """
    defaults = dict(GUIDE_LAYOUT_FIELD_DEFAULTS)
    defaults.update(GUIDE_LAYOUT_EXTRA_DEFAULTS)
    defaults['field_order'] = list(GUIDE_CELL_FIELDS)
    defaults['collapse_gaps'] = bool(cfg.get('display', {}).get('guide_collapse_gaps', True))
    if mobile:
        defaults.update(GUIDE_LAYOUT_MOBILE_OVERRIDES)
    return defaults


def _coerce_layout_value(key, value, default):
    """One stored value validated against its default's type, or None to reject it.

    Every value used to be coerced with bool(), which was right while every Layout setting
    was a checkbox. Now that sort and the mobile field order live in the same dict, a blind
    bool() would silently turn `field_order` into True - so the type of the default is what
    decides how the stored value is read, and anything that does not fit is dropped rather
    than half-converted.
    """
    if key == 'field_order':
        if not isinstance(value, list):
            return None
        # Unknown names are dropped (a retired field) and missing ones appended in the
        # canonical order (a field added after this pref was written), so a stale stored
        # order can never hide a field from the sheet or render one nothing knows about.
        seen = [f for f in value if f in GUIDE_CELL_FIELDS]
        ordered = list(dict.fromkeys(seen))
        ordered.extend(f for f in GUIDE_CELL_FIELDS if f not in ordered)
        return ordered
    if key == 'sort_key':
        return value if value in GUIDE_SORT_KEYS else None
    if isinstance(default, bool):
        return bool(value)
    return None


# The group page's What's On card (dev/changelog/1324): its own keys, so it never reshapes
# the TV Guide or the channel page's card, and its own defaults - mockup 46's approved
# shape, with every time field but duration on. `fold_same` is the card's one control the
# guide does not have; rec_status and tag_dots are not offered there (guide.js draws the
# recording chip on the group's own row only).
GROUP_WHATSON_LAYOUT_PREF_KEY = 'group_whatson_layout_desktop'
GROUP_WHATSON_LAYOUT_MOBILE_PREF_KEY = 'group_whatson_layout_mobile'
GROUP_WHATSON_LAYOUT_DEFAULTS = {
    'fold_same': False,
    'subtitle': True,
    'description': True,
    'start_time': True,
    'end_time': True,
    'duration': False,
    'tag_dots': False,
    'collapse_gaps': False,
}


def read_group_whatson_layout(cfg, mobile=False):
    """The group What's On card's stored Layout, read through read_guide_layout()'s merge
    rules under the card's own key and defaults."""
    return read_guide_layout(
        cfg, GROUP_WHATSON_LAYOUT_MOBILE_PREF_KEY if mobile else GROUP_WHATSON_LAYOUT_PREF_KEY,
        mobile=mobile, overrides=GROUP_WHATSON_LAYOUT_DEFAULTS)


def read_guide_layout(cfg, pref_key, mobile=False, overrides=None):
    """Stored Layout pref merged over the defaults, ignoring keys we don't know about.

    An unknown key in a stale pref must never reach the template (it would render a
    checkbox nothing reads), and a newly-added field must keep its default rather than
    coming back False just because the stored dict predates it.

    Public because the channel detail page's "What's On" card embeds the same grid and
    reads its own Layout through here, under its own pref keys (dev/changelog/349). This
    module owns the defaults and the merge rules for every caller; a second reader would
    be a second set of them. `overrides` is a caller's own defaults over the guide's, and
    may name a key the guide does not have.
    """
    layout = _guide_layout_defaults(cfg, mobile=mobile)
    if overrides:
        layout.update(overrides)
    pref = db.session.get(UserPref, pref_key)
    if pref and pref.value:
        try:
            stored = json.loads(pref.value)
        except ValueError:
            stored = None
        if isinstance(stored, dict):
            for key, value in stored.items():
                if key not in layout:
                    continue
                coerced = _coerce_layout_value(key, value, layout[key])
                if coerced is not None:
                    layout[key] = coerced
    if mobile:
        # Not a default but a rule (13.9) - a pref written before the rule existed, or by a
        # hand-edited row, must still never put a description in a phone-width cell.
        layout['description'] = False
    return layout


def _load_tags():
    return Tag.query.all()


def epg_source_names() -> dict:
    """{source_id: name} for every EPG source - one small query per request."""
    return dict(db.session.query(EpgSource.id, EpgSource.name))


def _program_dict(ch, entry, start, stop, *, stream_url, template, tag_cleanup, rec, all_tags,
                  tags_by_name, tz, source_names, display_name=None, group_id=None,
                  listings_from=None, failed_rec=None):
    """Serialize one guide/search program cell (guide grid + extended search).

    entry=None → dummy filler slot for a channel with no EPG data.
    rec is the already-matched overlapping Recording (or None) - matching stays at
    call sites because the candidate set is built differently per route.
    failed_rec is the newest FAILED recording overlapping the slot, given only when rec is
    None. It is a fact of its own and never `has_recording`: that flag is what takes Record
    off the program, and a failed program stays recordable (dev/changelog/1457).
    display_name/group_id: set for channel-group rows - ch is then the group's
    active member (real recording target), display_name the group's name.
    source_names is epg_source_names(), read once per request: the record dialog names the
    EPG source a showing came from (DESIGN-epg-sources.md §9.4).
    """
    name = display_name or ch.name
    title = (entry.title or name) if entry else name
    sub_title = (entry.sub_title or '') if entry else ''
    description = (entry.description or '') if entry else ''
    category = (entry.category or '') if entry else ''
    suggested, sports_template = split_sports_name(template, render_filename_template(template, {
        'start_time': start,
        'stop_time': stop,
        'title': title,
        'sub_title': sub_title,
        'description': description,
        'channel_name': name,
        'category': category,
    }, tag_cleanup=tag_cleanup, tags_by_name=tags_by_name, tz=tz, keep_sports=True),
        (entry.title or '') if entry else '')
    has_rec = bool(rec)
    cell = {
        'id': entry.id if entry else None,
        'title': title,
        'sub_title': sub_title,
        'description': description,
        'start_time': start.strftime('%Y-%m-%dT%H:%M:%S'),
        'stop_time': stop.strftime('%Y-%m-%dT%H:%M:%S'),
        'category': category,
        'rating': (entry.rating or '') if entry else '',
        'guide_marks': mark_labels(entry) if entry else [],
        'source_name': source_names.get(entry.source_id) if entry else None,
        # The group member whose listing this is, when it is not the member the row
        # records from (dev/changelog/1116). None on a channel row and on the serving
        # member's own listings.
        'listings_from': listings_from,
        'stream_url': stream_url,
        'suggested_name': suggested,
        'channel_name': name,
        'channel_id': ch.id,
        'group_id': group_id,
        'has_recording': has_rec,
        'recording_id': rec.id if has_rec else None,
        'recording_status': rec.status if has_rec else None,
        # Why a finished recording is not the whole program, or None - the guide's mark
        # reads it so a 3-minute capture of a 100-minute program is not a green "Recorded"
        # (dev/changelog/1270). The caller loads the recording's segments with it.
        'recording_partial': partial_note(rec) if has_rec else None,
        # The user's own Stop, when it is the whole reason the file is short: a quiet mark of
        # its own rather than the amber Partial (dev/changelog/1287).
        'recording_stopped': stopped_early_note(rec) if has_rec else None,
        'recording_start_time': rec.start_time.strftime('%Y-%m-%dT%H:%M:%S') if has_rec else None,
        'recording_stop_time': rec.stop_time.strftime('%Y-%m-%dT%H:%M:%S') if has_rec else None,
        'recording_profile_id': rec.profile_id if has_rec else None,
        # Its own name, which Edit recording shows: the program's suggested name is what a
        # new recording would be called (dev/docs/BUGS.md 2026-12-19 04:23 PM).
        'recording_name': rec.name if has_rec else None,
        'recording_move_when_full': rec.move_when_account_full if has_rec else None,
        'failed_recording_id': failed_rec.id if failed_rec is not None and not has_rec else None,
        'is_dummy': entry is None,
        'matched_tags': _matched_tags(all_tags, entry.title, entry.sub_title, entry.description) if entry else [],
    }
    if sports_template is not None:
        # Only when the template has a {sports:...} field: the record dialog posts it back so
        # the join can fill those fields in (dev/changelog/1498).
        cell['suggested_name_template'] = sports_template
    return cell


@guide_bp.route('/api/guide/suggested-name', methods=['POST'])
def suggested_name_api():
    """The record modal's name for a showing under the profile now picked in it.

    The server-rendered `suggested_name` is named with the channel's default profile, and a
    profile carries its own template and tag cleanup, so picking another profile has to
    rename the showing the way picking one re-pads its times (dev/changelog/1161). The
    body is the program fields the modal already holds; `profile_id` null means no
    profile, i.e. the global naming."""
    from ..accounts import filename_naming_for
    data = request.get_json(silent=True) or {}
    profile = None
    profile_id = data.get('profile_id')
    if profile_id not in (None, ''):
        try:
            profile = db.session.get(RecordingProfile, whole_number(profile_id))
        except (TypeError, ValueError):
            return jsonify({'error': 'profile_id must be a profile id.'}), 400
        if profile is None:
            return jsonify({'error': 'That recording profile no longer exists.'}), 404
    try:
        start = datetime.fromisoformat(str(data.get('start_time', '')).replace('Z', ''))
        stop = datetime.fromisoformat(str(data.get('stop_time', '')).replace('Z', ''))
    except ValueError:
        return jsonify({'error': 'start_time and stop_time must be ISO times.'}), 400
    template, tag_cleanup = filename_naming_for(load_config(), profile)
    name, sports_template = split_sports_name(template, render_filename_template(template, {
        'start_time': start,
        'stop_time': stop,
        'title': str(data.get('title') or ''),
        'sub_title': str(data.get('sub_title') or ''),
        'description': str(data.get('description') or ''),
        'channel_name': str(data.get('channel_name') or ''),
        'category': str(data.get('category') or ''),
    }, tag_cleanup=tag_cleanup, keep_sports=True), str(data.get('title') or ''))
    return jsonify({'success': True, 'name': name, 'name_template': sports_template})


def _guide_row_entries(streak_threshold=DEFAULT_FAILING_STREAK_THRESHOLD):
    """Ordered guide rows - see channel_groups.guide_row_targets(), which owns the
    definition so the automatic health check probes the same member this paints
    (dev/changelog/752).

    Batches the members' latest tests here rather than leaving the helper to do it,
    because rank_members' bitrate tie-break needs the map and app/channel_groups.py has
    no business reaching into the guide's own query layer for it. The extra
    in_guide-group query the helper then repeats is one constant statement per render,
    not per row."""
    groups = ChannelGroup.query.filter_by(in_guide=True).options(*member_eager_options()).all()  # guide-flag-read-ok: a group's own row flag
    # One batched fetch for every group's members, not one query per group in the loop.
    all_member_ids = [m.channel_id for g in groups for m in g.memberships]
    latest_by_channel = _latest_tests_by_channel(all_member_ids, for_job_id=ANY_JOB)
    return guide_row_targets(streak_threshold=streak_threshold,
                             latest_by_channel=latest_by_channel)


def _one_group_row(group, streak_threshold):
    """([row entry], records) for one group's row, in or out of the guide.

    The row names the member guide_row_targets() would - serving_member() over the same
    inputs. A group nobody records from has no serving member and paints no guide row, so
    its card shows what the row would hold, led by the best-ranked channel, and `records`
    is False: nothing may be recorded from it."""
    latest = _latest_tests_by_channel([m.channel_id for m in group.memberships], for_job_id=ANY_JOB)
    serving = serving_member(group, latest, streak_threshold=streak_threshold,
                             blocked_account_ids=blocked_account_ids_now()).member
    if serving is not None:
        return [('group', group, serving)], True
    ranked = rank_members(member_channels(group.memberships), latest,
                          streak_threshold=streak_threshold)
    return ([('group', group, ranked[0])] if ranked else []), False


def _schedules_payload(group, row, ref_entries, lead_stream_id, cell, entries_by_channel,
                       cfg, records, source_names):
    """The What's On card's schedules for `group` (dev/changelog/1324): every distinct
    schedule its channels carry (channel_groups.member_schedules()), each judged program by
    program against the group's own row (`row`, whose listings are `ref_entries`) with
    epg_sources.listing_agreement(). Also marks the row's own programs.

    `lead_stream_id` is the provider channel the row's listings start from. Works over rows
    the caller already holds - `entries_by_channel` is epg_api's one
    windowed query, which covers every member - plus keys_read()'s two queries, so the
    cost does not grow with the member count. `cell` builds one program dict the way the
    group row's are built, so a schedule's cell records from the group, as the row does."""
    now = datetime.utcnow()
    members = member_channels(group.memberships)
    recording_on = {m.channel_id: bool(m.recording_enabled) for m in group.memberships}
    cs = case_sensitive_matching(cfg)
    reads = keys_read(members, cs)

    def listing(e):
        return Listing(e.title, e.sub_title, e.description, e.start_time, e.stop_time)

    ref = [listing(e) for e in ref_entries]
    # A group row with no listings at all is the guide's one-hour dummy slots; there is
    # nothing to judge against and every schedule reads as having no listings.
    seen_starts = set()
    for p, x in (zip(row['programs'], ref) if ref else ()):
        if x.start in seen_starts:
            p['agreement'] = AGREE_DOUBLED
        elif x.stop <= now:
            p['agreement'] = AGREE_PAST
        else:
            p['agreement'] = AGREE_REFERENCE
        seen_starts.add(x.start)
    if not ref:
        for p in row['programs']:
            p['agreement'] = AGREE_REFERENCE

    def member(ch):
        return {'id': ch.id, 'name': ch.name, 'account_name': ch.account.name,
                'recording_enabled': recording_on.get(ch.id, False)}

    verdict_order = {v: i for i, v in enumerate(COMPARE_VERDICTS)}
    # Every member is the group's one channel, so any of their names, or the group's, as a
    # title is that channel's name standing in for a program.
    placeholders = placeholder_names([group.name] + [ch.name for ch in members])
    rows = []
    for s in member_schedules(members, reads, entries_by_channel, cs):
        entries = entries_by_channel.get(s.channels[0].id, [])
        cmp, agreements, lacking = listing_agreement(ref, [listing(e) for e in entries], now,
                                                     placeholders=placeholders)
        programs = []
        for e, a in zip(entries, agreements):
            p = cell(e)
            # A schedule's row, not the group's: the recording chip is drawn on the
            # group's own row only (guide.js::cellActiveFields).
            p['on_schedule'] = True
            p['agreement'] = a.kind
            p['gap'] = a.gap
            p['renamed'] = a.renamed
            p['partner'] = ({'title': a.partner.title, 'start_time': iso_seconds_or_none(a.partner.start),
                             'stop_time': iso_seconds_or_none(a.partner.stop)} if a.partner else None)
            programs.append(p)
        key = f'{s.source_id or 0}:{s.file_id}'
        if s.split:
            key += f':{s.channels[0].id}'
        rows.append({
            'key': key,
            'epg_id': s.file_id,
            'spellings': s.spellings,
            'source_name': source_names.get(s.source_id) if s.source_id is not None else None,
            'lead': any(ch.provider_channel_id == lead_stream_id for ch in s.channels),
            'split': s.split,
            'verdict': cmp.verdict,
            'counts': {'compared': cmp.compared, 'same': cmp.same, 'moved': cmp.moved,
                       'different': cmp.different, 'only_guide': cmp.only_active,
                       'only_here': cmp.only_other, 'doubled': cmp.doubled_other,
                       'renamed': cmp.renamed, 'placeholder': cmp.placeholder_other,
                       'largest_move_min': (int(cmp.largest_move.total_seconds() // 60)
                                            if cmp.largest_move else None)},
            'ends': iso_seconds_or_none(max((e.stop_time for e in entries), default=None)),
            'members': [member(ch) for ch in s.channels],
            'programs': programs,
            'missing': [{'title': x.title, 'start_time': iso_seconds_or_none(x.start), 'stop_time': iso_seconds_or_none(x.stop)}
                        for x in lacking],
        })
    rows.sort(key=lambda r: (not r['lead'], verdict_order[r['verdict']], r['epg_id'].lower()))
    return {
        'records': records,
        'serving_name': row.get('active_channel_name'),
        'pinned_name': row.get('listings_pinned_name'),
        'borrowed': row.get('listings_from') or [],
        'lead_key': next((r['key'] for r in rows if r['lead']), None),
        'rows': rows,
        'no_epg_id': [member(ch) for ch in members if not reads[ch.id].key],
    }


@guide_bp.route('/guide')
def guide():
    accounts = Account.query.order_by(Account.created_at).all()
    if not accounts:
        return render_template('guide_empty.html', reason='no_accounts')
    cfg = load_config()
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    rows = []
    entries = _guide_row_entries(streak_threshold)
    # A group's badge counts channels: a provider stream once (dev/changelog/1893).
    counts = channel_counts(obj.id for kind, obj, _active in entries if kind == 'group')
    # A channel's own row is drawn under the name and logo a lineup gives it.
    # A group's row wears the logo of the channel serving it, by the same rule
    # (dev/changelog/2152).
    lineup_names = provider_lineups.named(
        (obj if kind == 'channel' else active).provider_channel_id
        for kind, obj, active in entries if kind == 'channel' or active is not None)
    for kind, obj, active in entries:
        if kind == 'channel':
            lineup_logo = (lineup_names.get(obj.provider_channel_id) or (None, None))[1]
            rows.append({
                'dom_id': obj.id, 'name': provider_lineups.shown_name(lineup_names, obj),
                'logo_url': resolve_logo_url(obj, lineup_logo),
                'notes': obj.notes,
                'is_group': False, 'member_count': 0,
            })
        else:
            rows.append({
                'dom_id': f'g{obj.id}', 'group_id': obj.id, 'name': obj.name,
                'logo_url': (resolve_logo_url(
                    active, (lineup_names.get(active.provider_channel_id) or (None, None))[1])
                    if active is not None else ''),
                'notes': None,
                'is_group': True, 'member_count': counts[obj.id].channels,
            })
    if not rows:
        return render_template('guide_empty.html', reason='no_channels')
    profiles = RecordingProfile.query.order_by(RecordingProfile.name).all()
    tags = Tag.query.order_by(Tag.name).all()

    # The rendered span is the same window the EPG importer stores, so the guide can never
    # promise more days than it has data for. DESIGN.md 12.1 forbids a typed day count in any
    # visible string, so this value feeds every piece of copy naming the window length.
    window_days = max(1, int(cfg.get('sync', {}).get('epg_days_ahead', 3) or 3))

    # Both breakpoints' Layout state is rendered into the page, because which one applies is
    # a CSS media query the server cannot see (12.3 as amended: separate keys per
    # breakpoint). The desktop dict also renders the popover's checkboxes; mobile's Layout
    # is a JS-built sheet, so its dict only ever reaches guide.js.
    layout = read_guide_layout(cfg, GUIDE_LAYOUT_PREF_KEY)
    layout_mobile = read_guide_layout(cfg, GUIDE_LAYOUT_MOBILE_PREF_KEY, mobile=True)

    # Where "Search whole guide" goes now the Extended Search modal is retired
    # (dev/changelog/416). Built through SearchState.to_params() rather than spelled in the
    # template, so this search's parameters have one speller across every entry point.
    from .channels import airing_search_url
    from ..guide_check_view import check_view
    from ..tz_utils import is_24h

    return render_template('guide.html', rows=rows, profiles=profiles,
                           guide_tags=guide_tags(tags), guide_window_days=window_days,
                           guide_layout=layout,
                           guide_layout_pref_key=GUIDE_LAYOUT_PREF_KEY,
                           guide_layout_mobile=layout_mobile,
                           guide_layout_mobile_pref_key=GUIDE_LAYOUT_MOBILE_PREF_KEY,
                           airing_search_url=airing_search_url(),
                           # The program chooser's Other airings: "where else is THIS
                           # program on", so program titles only.
                           program_airings_url=airing_search_url(fields=('epg-title',)),
                           guide_check=check_view(cfg, len(rows), get_display_tz(), is_24h()),
                           guide_tab='check' if request.args.get('tab') == 'check' else 'guide')


def _group_filter_accounts(groups, cfg) -> dict:
    """{group id: set of account ids}: Filter's Account and Provider on a group's row. Every
    account that carries a channel the group can record from: a member with Recording on,
    less the accounts a person turned off for it (recording_copies.group_allows() asks the
    same of one row). One query for the answers turned off, one for the carriers."""
    from ..database import ChannelGroupMemberAccountOff
    from ..output_feed import carrier_accounts
    recording = [(g.id, m) for g in groups for m in g.memberships
                 if m.recording_enabled and m.provider_channel_id is not None]
    if not recording:
        return {}
    offs = {}
    for chunk in chunked(sorted({m.id for _gid, m in recording}), 900):
        for member_id, account_id in db.session.query(
                ChannelGroupMemberAccountOff.member_id, ChannelGroupMemberAccountOff.account_id
        ).filter(ChannelGroupMemberAccountOff.member_id.in_(chunk)):
            offs.setdefault(member_id, set()).add(account_id)
    carriers = carrier_accounts(sorted({m.provider_channel_id for _gid, m in recording}), cfg)
    out = {}
    for gid, m in recording:
        out.setdefault(gid, set()).update(
            carriers.get(m.provider_channel_id, frozenset()) - offs.get(m.id, set()))
    return out


def _filter_accounts():
    """{account id: {name, provider}}: Filter's Account and Provider on a guide grid
    (guide.js::buildProgramFilter), keyed on the id since two accounts may share a name.
    `provider` is its provider's name, or None for an account on none. One query."""
    from ..database import Provider
    rows = (db.session.query(Account.id, Account.name, Provider.name)
            .outerjoin(Provider, Account.provider_id == Provider.id).all())
    return {aid: {'name': name, 'provider': prov} for aid, name, prov in rows}


def guide_tags(tags):
    """Filter's Tag values on a guide grid (guide.js::buildProgramFilter): every tag, so a
    tag no program in the window carries can still be asked for."""
    return [{'id': t.id, 'name': t.name, 'color': t.color} for t in tags]


@guide_bp.route('/guide/channels')
def channel_browser():
    """Old URL - moved to the consolidated Channels hub."""
    return redirect(url_for('channels.channel_browser', **request.args))


@guide_bp.route('/guide/epg')
def epg_status():
    """Old URL - the EPG Browser page it used to open is retired (dev/changelog/631);
    the consolidated Channels hub is the closest surviving page."""
    return redirect(url_for('channels.channel_browser', **request.args))


@guide_bp.route('/api/guide/saved-searches')
def list_saved_searches():
    searches = SavedSearch.query.order_by(db.func.lower(SavedSearch.query_text)).all()
    return jsonify({'results': [{'id': s.id, 'query': s.query_text} for s in searches]})


@guide_bp.route('/api/guide/saved-searches', methods=['POST'])
@retry_on_locked()
def create_saved_search():
    query = (request.get_json(silent=True) or {}).get('query', '').strip()
    if len(query) < 2 or len(query) > 255:
        return jsonify({'error': 'Query must be between 2 and 255 characters'}), 400

    saved = SavedSearch.query.filter(db.func.lower(SavedSearch.query_text) == query.lower()).first()
    if saved is None:
        saved = SavedSearch(query_text=query)
        db.session.add(saved)
        db.session.commit()

    return jsonify({'success': True, 'id': saved.id, 'query': saved.query_text})


@guide_bp.route('/api/guide/saved-searches/<int:search_id>/delete', methods=['POST'])
@retry_on_locked()
def delete_saved_search(search_id):
    saved = db.session.get(SavedSearch, search_id)
    if saved is not None:
        db.session.delete(saved)
        db.session.commit()
    return jsonify({'success': True})


def give_own_guide_row(channel):
    """Give `channel` its own guide row at the end of the guide, without committing. The
    one spelling of the write behind every Add to Guide - this route, the channel page's
    form (routes/channels.py::toggle_channel) and the example channels (app/examples.py) -
    so none of them can leave out the event or the hiding recompute."""
    # Channels and groups share one guide ordering space - the next slot must
    # clear both, or a channel lands on a group's sort position. The row is the provider
    # channel's, so every account's row of the stream gains it (dev/changelog/2043).
    channel_answers.give_guide_row(channel, _next_guide_sort_order())


@guide_bp.route('/api/guide/channels/<int:channel_id>/add', methods=['POST'])
@retry_on_locked()
def add_channel_to_guide(channel_id):
    """Give THIS channel its own guide row, which is what the button says and now all it
    does. The row is its provider channel's: asked on one account's row of a stream that
    already has it, this changes nothing and answers that the channel is in the guide.
    Group membership is irrelevant here: it used to redirect the write onto the member's
    group, so the guide gained a row nobody asked for while the channel the user clicked
    gained nothing (dev/changelog/751). A group's own row is added from the group."""
    channel = db.session.get(Channel, channel_id)
    if channel is None:
        return jsonify({'error': 'Channel not found'}), 404

    force = request.args.get('force') == '1' or bool((request.get_json(silent=True) or {}).get('force'))

    note = None
    if not channel.in_guide:
        if not force:
            conflicts = _guide_conflicts(channel)
            if conflicts:
                return jsonify({
                    'success': False,
                    'duplicate_warning': True,
                    'channel_id': channel.id,
                    'channel_name': channel.name,
                    'conflicting_channels': [{'id': c.id, 'name': c.name,
                                              'account': c.account.name} for c in conflicts],
                })
        give_own_guide_row(channel)
        db.session.commit()
        # The same sentence the channel page's flash carries (dev/changelog/1271).
        if channel.test_enabled:
            note = guide_check_note(check_owner.guide_job())

    return jsonify({'success': True, 'in_guide': True, 'channel_name': channel.name,
                    'note': note})


@guide_bp.route('/api/guide/channels/remove', methods=['POST'])
@retry_on_locked()
def remove_channels_from_guide():
    """Take each named channel's OWN guide row away - the exact inverse of
    `add_channel_to_guide`, and nothing wider. Group membership is untouched: a member
    whose group holds a row still has its listings on screen afterwards, which is why the
    two questions have separate spellings in the search vocabulary (`guiderow` vs
    `guidegroup`, dev/changelog/791).

    Deliberately not the `remove-duplicates` route, whose bare-`channel_ids` branch looks
    like this one: that one exists to carry the dedup transfer (guide listing, group
    membership, schedules and test enrollment move to the kept channel) and answers a
    different question. Bulk rather than per-channel because, unlike adding, there is no
    per-channel question to ask - one request is one transaction and one recompute.
    """
    try:
        ids = _parse_requested_ids((request.get_json(silent=True) or {}).get('channel_ids'))
    except _BadRequestedIds as err:
        return jsonify({'error': str(err)}), 400
    if not ids:
        return jsonify({'error': 'Select some channels first.'}), 400

    # Re-fetched inside the retried unit, per the retry rule: a rolled-back session expires
    # every pending change, so rows read outside would commit an empty transaction and
    # report success.
    removed = []
    for ch in Channel.query.filter(Channel.id.in_(ids)).all():
        # Already out of the guide is a no-op, not an error: the client's button is an
        # offer, never the gate, and a stale row payload must not be able to fail a
        # request the database says is already satisfied. Two named rows of one stream
        # are one guide row, and the second finds it gone.
        if channel_answers.take_guide_row(ch):
            removed.append(ch.id)
    db.session.commit()
    return jsonify({'success': True, 'removed': removed})


@guide_bp.route('/api/guide/channels/remove-duplicates', methods=['POST'])
def remove_duplicate_channels_from_guide():
    """Bulk-remove losing duplicate channels from the TV Guide (sets in_guide=False),
    optionally transferring each removed channel's guide listing/group membership/
    scheduled recordings/health-check enrollment to the channel kept in its place
    (channel_successors.replace() with DEDUP_PIECES, the same writer Re-point uses)."""
    data = request.get_json(force=True, silent=True) or {}
    # `removals` (dedup path) carries a keep_channel_id per entry; a bare channel_ids
    # list is normalized into the same shape here.
    removals = data.get('removals')
    if removals is None:
        removals = [{'channel_id': cid} for cid in (data.get('channel_ids') or [])]
    if not removals:
        return jsonify({'error': 'No channels specified'}), 400
    transfer = bool(data.get('transfer'))

    from .. import channel_successors as successors
    cfg = load_config() if transfer else None
    results = []

    # One unit, one commit; replace()'s side effects run after it (after_commit below).
    @retry_on_locked()
    def _remove_and_commit():
        results.clear()     # a retried attempt names only what it moved
        removed, transferred, transfer_skipped = [], [], []
        _remove_from_guide(removals, transfer, cfg, results, removed, transferred,
                           transfer_skipped)
        db.session.commit()
        return removed, transferred, transfer_skipped

    removed, transferred, transfer_skipped = _remove_and_commit()
    successors.after_commit(results)
    return jsonify({'success': True, 'removed': removed, 'transferred': transferred,
                    'transfer_skipped': transfer_skipped})


def _remove_from_guide(removals, transfer, cfg, results, removed, transferred, transfer_skipped):
    """The body of the guide's Remove Duplicate Channels: mutates and does not commit."""
    from .. import channel_successors as successors
    for r in removals:
        cid = r.get('channel_id')
        ch = db.session.get(Channel, cid)
        if ch is None or not ch.in_guide:
            continue
        did_transfer = False
        if transfer:
            keep_id = r.get('keep_channel_id')
            keeper = db.session.get(Channel, keep_id) if keep_id else None
            problem = transfer_keeper_problem(ch, keeper)
            if problem:
                transfer_skipped.append({'channel_id': cid, 'reason': problem})
            else:
                results.append(successors.replace(ch, keeper, successors.DEDUP_PIECES,
                                                  successors.SURFACE_DEDUP, cfg=cfg))
                transferred.append(cid)
                did_transfer = True
        if not did_transfer:
            channel_answers.take_guide_row(ch)
            removed.append(cid)
    # Both halves change protection: a removal drops a guide row, and a transfer moves one
    # (plus its group memberships) from one channel to another. Every channel named in the
    # request is recomputed rather than only the removed ones, so the keeper is covered too.
    from ..provider_channels import with_other_carriers
    channel_hiding.recompute(with_other_carriers(
        [r.get('channel_id') for r in removals if r.get('channel_id')]
        + [r.get('keep_channel_id') for r in removals if r.get('keep_channel_id')]))


@guide_bp.route('/api/guide/epg')
def epg_api():
    start_str = request.args.get('start', '')
    end_str = request.args.get('end', '')
    try:
        window_start = datetime.fromisoformat(start_str.replace('Z', ''))
        window_end = datetime.fromisoformat(end_str.replace('Z', ''))
    except (ValueError, AttributeError):
        return jsonify({'error': 'Invalid start/end parameters'}), 400

    cfg = load_config()
    streak_threshold = cfg.get('channel_testing', {}).get(
        'failing_streak_threshold', DEFAULT_FAILING_STREAK_THRESHOLD)
    # Hoisted beside cfg, not read inside the per-program loop below - _program_dict runs
    # once per cell and get_display_tz() is a load_config() (dev/docs/BUGS.md 2026-08-05).
    tz = get_display_tz()

    channel_id_param = request.args.get('channel_id', type=whole_number)
    group_id_param = request.args.get('group_id', type=whole_number)
    # The group page's What's On card: the group's row plus every distinct schedule its
    # channels carry, judged against it (dev/changelog/1324).
    want_schedules = bool(group_id_param) and request.args.get('schedules') == '1'
    group_records = True
    if channel_id_param:
        # Single-channel view (e.g. the channel detail page) - works regardless of
        # in_guide/grouping, since a channel can have EPG data without being in the guide.
        row_entries = [('channel', ch, None) for ch in Channel.query.filter_by(id=channel_id_param).all()]
    elif group_id_param:
        # One group's row whether or not it is in the guide - the card is for checking a
        # group before it goes in.
        group = (ChannelGroup.query.options(*member_eager_options(with_accounts=True))
                 .filter_by(id=group_id_param).first())
        if group is None:
            return jsonify({'error': 'Merged channel not found'}), 404
        row_entries, group_records = _one_group_row(group, streak_threshold)
    else:
        row_entries = _guide_row_entries(streak_threshold)

    # Load all recordings in the time window for has_recording check
    # Segments come with them: partial_note() reads a finished recording's capture spans,
    # and a lazy load per recording would make the grid one query per recording.
    # A cancelled (ABORTED) recording never reaches the guide. A FAILED one does, as a mark
    # of its own beside a Record that is still offered (dev/changelog/1457).
    in_window = Recording.query.options(selectinload(Recording.segments)).filter(
        Recording.start_time < window_end,
        Recording.stop_time > window_start,
        Recording.status != REC_STATUS_ABORTED,
    ).all()
    window_recordings = [r for r in in_window if r.status != REC_STATUS_FAILED]
    # Newest first, so a program that failed twice names its latest attempt.
    failed_indexes = _build_rec_indexes(sorted(
        (r for r in in_window if r.status == REC_STATUS_FAILED), key=lambda r: -r.id))

    # group_id/channel_id/URL indexes (a channel can have more than one recording in
    # the window). Group-backed recordings key off group_id because failover can rewrite
    # their url mid-recording; channel-backed ones off channel_id because provider URL
    # drift can rewrite the channel's url out from under a frozen rec.url.
    rec_indexes = _build_rec_indexes(window_recordings)

    # ch = the row's recording target (a group row's current best member). Also pull in
    # every OTHER member of each group so the EPG-fallback and members-list ranking below
    # (rank_members) has bitrate data for the whole group, not just its active member.
    target_ids = [ch.id for _, obj, active in row_entries
                  for ch in [active if active is not None else obj]]
    other_member_ids = [m.channel_id for kind, obj, _ in row_entries if kind == 'group'
                        for m in obj.memberships]
    latest_test_by_channel = _latest_tests_by_channel(target_ids + other_member_ids, for_job_id=ANY_JOB)
    dup_titles = duplicates_within([obj for kind, obj, _ in row_entries if kind == 'channel'])
    # 'missing' surfaces provider-removed channels in the guide's own channel column
    # (dev/changelog/626) - the same derived state /channels and the EPG deep search already
    # show. Scoped to individual channel rows only, same as dup_titles above: a group's
    # lifecycle isn't a single channel's to report.
    lifecycle = lifecycle_states_for_channels(
        [obj for kind, obj, _ in row_entries if kind == 'channel'], cfg)
    # Whether each channel row's account's last sync listed it, and whether another channel
    # carries the same stream now: the proposals the channel page's Replace offers, so the
    # pill's tooltip and the page cannot disagree (DESIGN-channel-successors.md section 9).
    replacing = guide_rows_view(
        [obj for kind, obj, _ in row_entries if kind == 'channel'], lifecycle)
    all_tags = _load_tags()
    # Hoisted beside all_tags rather than derived per cell: the grid renders thousands of
    # program cells and render_filename_template would otherwise issue its own Tag query
    # for each one whenever a tag-cleanup list is set (dev/changelog/441).
    tags_by_name = {t.name: t for t in all_tags}
    source_names = epg_source_names()

    # One windowed query for every channel the page might need entries for (target_ids
    # plus every other group member the fallback loop below may probe), grouped in
    # Python - not one EPGEntry query per row (dev/changelog/567, BUGS.md 2026-08-11).
    #
    # A listing is its provider channel's (dev/changelog/2039): read once per stream, then
    # handed to every row of it the page holds, so `entries_by_channel` is still keyed on a
    # channel row and two rows of one stream share one list.
    from ..provider_channels import of_rows
    stream_of = of_rows(target_ids + other_member_ids)
    entries_by_stream = {}
    for chunk in chunked(sorted(set(stream_of.values())), 900):
        for entry in EPGEntry.query.filter(
                EPGEntry.provider_channel_id.in_(chunk),
                EPGEntry.start_time < window_end,
                EPGEntry.stop_time > window_start,
        ).order_by(EPGEntry.provider_channel_id, EPGEntry.start_time):
            entries_by_stream.setdefault(entry.provider_channel_id, []).append(entry)
    entries_by_channel = {cid: entries_by_stream[pc_id] for cid, pc_id in stream_of.items()
                          if pc_id in entries_by_stream}

    def _entries_in_window(channel_id):
        return entries_by_channel.get(channel_id, [])

    result_channels = []
    schedules_payload = None
    group_counts = channel_counts(obj.id for kind, obj, _active in row_entries if kind == 'group')
    # A channel's own row is drawn under the name and logo a lineup gives it.
    lineup_names = provider_lineups.named(
        obj.provider_channel_id for kind, obj, _active in row_entries if kind == 'channel')
    # Filter's Account and Provider match a channel row on every account that carries its
    # stream, not only the lead carrier it is drawn as. One query.
    from ..output_feed import carrier_accounts
    row_carriers = carrier_accounts(list({
        obj.provider_channel_id for kind, obj, _active in row_entries
        if kind == 'channel' and obj.provider_channel_id is not None}), cfg)
    # A group row on every account of a channel it can record from (mockup 105,
    # dev/changelog/2118). Two queries for every group row together.
    group_accounts = _group_filter_accounts(
        [obj for kind, obj, _active in row_entries if kind == 'group'], cfg)
    for kind, obj, active in row_entries:
        group = obj if kind == 'group' else None
        ch = active if group is not None else obj
        lineup_name, lineup_logo = ((None, None) if group is not None
                                    else lineup_names.get(ch.provider_channel_id) or (None, None))
        display_name = group.name if group is not None else lineup_name

        template, tag_cleanup = _effective_filename_naming(cfg, ch, group)
        default_profile = default_profile_for(ch, group)
        ranked = pinned = None
        listings_names = {}
        if group is None:
            entries = _entries_in_window(ch.id)
        else:
            # Feeds differ in EPG coverage and quality, so a group row's listings come
            # from a chain: the member the user pinned, then the serving member, then the
            # rest by rank, each filling only the time nothing earlier covers (display
            # only - ch stays the record target, dev/changelog/1116).
            ranked = rank_members(member_channels(group.memberships), latest_test_by_channel,
                                  streak_threshold=streak_threshold)
            pinned = guide_listings_member(group)
            # Walked by provider channel, so the serving member reached through another
            # account's row is not a second link of its own stream.
            links = ([pinned] if pinned is not None else []) + [ch] + list(ranked)
            chain = list(dict.fromkeys(m.provider_channel_id for m in links
                                       if m.provider_channel_id is not None))
            entries = fill_listings(chain, entries_by_stream)
            listings_names = {m.provider_channel_id: m.name for m in ranked}
        # Which members other than the one it records from supplied this row's listings,
        # so the row can say so rather than leave a borrowed schedule looking like its own.
        borrowed_ids = list(dict.fromkeys(
            e.provider_channel_id for e in entries
            if e.provider_channel_id != ch.provider_channel_id)) if group is not None else []

        stream_url = normalize_url(ch.stream_url, ch.account, cfg)
        channel_recs = _candidate_recs(rec_indexes, ch, stream_url, group)
        failed_recs = _candidate_recs(failed_indexes, ch, stream_url, group)

        def recs_for(start, stop, live=channel_recs, failed=failed_recs):
            """{'rec', 'failed_rec'} for one slot: the live recording, else the failed one."""
            rec = _match_recording(live, start, stop)
            return {'rec': rec,
                    'failed_rec': None if rec else _match_recording(failed, start, stop)}

        programs = []

        if not entries:
            # No EPG data - generate 1-hour dummy slots so the guide stays usable
            slot = window_start.replace(minute=0, second=0, microsecond=0)
            while slot < window_end:
                slot_end = slot + timedelta(hours=1)
                programs.append(_program_dict(
                    ch, None, slot, slot_end,
                    stream_url=stream_url, template=template,
                    tag_cleanup=tag_cleanup, **recs_for(slot, slot_end), all_tags=all_tags,
                    tags_by_name=tags_by_name, tz=tz, source_names=source_names,
                    display_name=display_name,
                    group_id=group.id if group is not None else None,
                ))
                slot = slot_end
        else:
            for entry in entries:
                programs.append(_program_dict(
                    ch, entry, entry.start_time, entry.stop_time,
                    stream_url=stream_url, template=template,
                    tag_cleanup=tag_cleanup,
                    **recs_for(entry.start_time, entry.stop_time), all_tags=all_tags,
                    tags_by_name=tags_by_name, tz=tz, source_names=source_names,
                    display_name=display_name,
                    group_id=group.id if group is not None else None,
                    listings_from=listings_names.get(entry.provider_channel_id)
                    if entry.provider_channel_id != ch.provider_channel_id else None,
                ))

        lt = latest_test_by_channel.get(ch.id)
        lifecycle_state, lifecycle_since = lifecycle.get(ch.id, (None, None)) if group is None else (None, None)
        seen_rec_ids = set()
        channel_rec_dicts = []
        for r in channel_recs:
            if r.id in seen_rec_ids:
                continue
            seen_rec_ids.add(r.id)
            channel_rec_dicts.append({
                'id': r.id,
                'start_time': r.start_time.strftime('%Y-%m-%dT%H:%M:%S'),
                'stop_time': r.stop_time.strftime('%Y-%m-%dT%H:%M:%S'),
                'status': r.status,
                'partial': partial_note(r),
                # What a click where it runs names and opens (guide.js::openRecOrProgram).
                'name': r.name,
                'profile_id': r.profile_id,
                'move_when_account_full': r.move_when_account_full,
            })
        row = {
            # Group rows use a synthetic 'g<id>' - matches the data-channel-id the
            # template rendered, and stays stable if the active member shifts
            # between refreshes. Programs carry the real channel_id for recording.
            'id': f'g{group.id}' if group is not None else ch.id,
            'name': display_name or ch.name,
            'logo_url': resolve_logo_url(ch, lineup_logo),
            # The mobile channel sheet names the owning account (13.10).
            'account_name': ch.account.name,
            'account_id': ch.account_id,
            'filter_account_ids': sorted(
                (row_carriers.get(ch.provider_channel_id) if group is None
                 else group_accounts.get(group.id)) or {ch.account_id}),
            # A group row pre-selects the group's default profile over the serving member's
            # own (dev/changelog/1117).
            'default_profile_id': default_profile.id if default_profile is not None else None,
            'programs': programs,
            'recordings': channel_rec_dicts,
            'last_test_status': lt.status if lt else None,
            'last_test_at': lt.test_started_at.strftime('%Y-%m-%dT%H:%M:%S') if lt else None,
            'last_test_resolution': lt.resolution if lt else None,
            'last_test_fps': lt.fps if lt else None,
            'last_test_bitrate_kbps': lt.bitrate_kbps if lt else None,
            # Audio half of the channel column's tech readout (DESIGN.md 12.4)
            'last_test_audio_codec': lt.audio_codec if lt else None,
            'last_test_audio_channels': lt.audio_channels if lt else None,
            'last_test_drop_count': lt.drop_count if lt else None,
            'last_test_error_detail': lt.error_detail if lt else None,
            'health_score': ch.health_score,
            'manual_health_adjustment': ch.manual_health_adjustment,
            'health_score_sample_count': ch.health_score_sample_count,
            'duplicate_title': dup_titles.get(ch.id) if group is None else None,
            'lifecycle': lifecycle_state,
            'lifecycle_date': lifecycle_since.strftime('%Y-%m-%d') if lifecycle_since else '',
            # Section 9: unlisted by its account's last sync (the group page's "Not in last
            # sync"), and how many channels carry the same stream. Channel rows only, as above.
            'lifecycle_unlisted': group is None and replacing.get(ch.id, {}).get('unlisted', False),
            'replacement_count': replacing.get(ch.id, {}).get('matches', 0) if group is None else 0,
        }
        if group is not None:
            row.update({
                'is_group': True,
                'group_id': group.id,
                'member_count': group_counts[group.id].channels,
                'active_channel_id': ch.id,
                'active_channel_name': ch.name,
                'members': [
                    {'name': m.name, 'account_name': m.account.name,
                     'effective_score': effective_score(m),
                     'scored': m.health_score is not None}
                    for m in ranked
                ],
                'listings_pinned_name': pinned.name if pinned is not None else None,
                'listings_from': [listings_names[cid] for cid in borrowed_ids],
            })
        result_channels.append(row)
        if want_schedules and group is not None:
            # Called only inside this iteration, so the loop's own ch/group/recs are the
            # ones it reads. A schedule's cell records from the group's row, never from a
            # channel the card happened to show (enforcement stays on the group path).
            def cell(entry):
                return _program_dict(
                    ch, entry, entry.start_time, entry.stop_time, stream_url=stream_url,
                    template=template, tag_cleanup=tag_cleanup,
                    **recs_for(entry.start_time, entry.stop_time), all_tags=all_tags, tags_by_name=tags_by_name, tz=tz,
                    source_names=source_names, display_name=group.name, group_id=group.id)
            schedules_payload = _schedules_payload(
                group, row, entries, chain[0], cell, entries_by_channel, cfg, group_records,
                source_names)

    payload = {
        'window_start': window_start.strftime('%Y-%m-%dT%H:%M:%S'),
        'window_end': window_end.strftime('%Y-%m-%dT%H:%M:%S'),
        'channels': result_channels,
        'accounts': _filter_accounts(),
    }
    if want_schedules:
        payload['schedules'] = schedules_payload or {'records': group_records, 'rows': [],
                                                     'no_epg_id': [], 'serving_name': None,
                                                     'pinned_name': None, 'lead_key': None}
    return jsonify(payload)
