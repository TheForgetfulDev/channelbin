"""Moving a single-channel recording to another channel with the same program when its
account has no connection free (dev/changelog/1611).

Two places move one: an auto-record rule or a league page's Record when it schedules
(`auto_rules.seat_choice()`), and record start, when the account turns out to be full or
blocked (`recorder.start_recording()`). Both ask this module whether the move is allowed and
in what order to try the channels, so the two cannot disagree.

Whether a move is allowed is a three-level setting, the narrowest answer winning: the
recording's own `Recording.move_when_account_full`, its profile's
`RecordingProfile.move_when_account_full`, then `recording.move_when_account_full` in
config.yaml (on by default). NULL on either column means "use the next level up". A group
recording is not governed by it at start: the group already chooses among the channels its owner
put in it. A rule's schedule-time move is, whatever its first choice is.

The order is the health tiers below, then health score, with a channel a person set to be tried
last (`channel_avoids.tried_last()`) after every other whatever its check said, and one whose
latest check found no picture never for a game while another has one. A channel nobody has tested is tried
after one whose latest check passed and before one whose latest check failed: a recording on
an unknown feed beats no recording at all. A check that does not count (a PPV, event or team channel
outside its game, app/event_channels.py) is no check here. With a language wanted, one that works in another
language goes between those two (app/audio_language.py). A channel on a failing streak is never taken.
"""
import logging
import re

from . import db
from .database import TEST_STATUS_CANCELLED, TEST_STATUS_COMPLETED

log = logging.getLogger(__name__)

LEVEL_RECORDING = 'recording'
LEVEL_PROFILE = 'profile'
LEVEL_GLOBAL = 'global'

#: The health tiers a move tries in order. Not a ranking of their own: health score ranks
#: inside each one.
TIER_PASSED = 0
TIER_UNTESTED = 1
TIER_LANGUAGE = 2      # it passed, in another language than the wanted one (audio_language)
TIER_FAILED = 3
TIER_NO_PICTURE = 4    # its latest check worked and found sound with no video (test_lookup.no_picture())
TIER_KEPT_OFF = 5      # a person kept it off the game; only start_candidates() gives it

#: Where a channel stands among all of a game's channels, before anything else is compared
#: (auto_rules._place_showings(), dev/changelog/2388). A health score alone moves nothing.
PLACE_USUAL = 0     # its latest check passed, or it has not been checked
PLACE_LANGUAGE = 1  # its latest check passed in another language than the wanted one
PLACE_FAILED = 2    # its latest check failed
PLACE_LAST = 3      # a person set it to be tried last
PLACE_NO_PICTURE = 4    # its latest check found no picture; skipped while another channel has one
PLACE_KEPT_OFF = 5  # a person kept it off this game: a last resort, never a refusal


def place_of(last: bool, tier: int) -> int:
    """The PLACE_* of a single channel: `last` is channel_avoids.tried_last(), `tier` its TIER_*."""
    if tier == TIER_NO_PICTURE:
        return PLACE_NO_PICTURE
    if last:
        return PLACE_LAST
    if tier == TIER_FAILED:
        return PLACE_FAILED
    return PLACE_LANGUAGE if tier == TIER_LANGUAGE else PLACE_USUAL


TIER_WORDS = {
    TIER_PASSED: 'its latest health check passed',
    TIER_UNTESTED: 'it has no health check that counts yet',
    TIER_LANGUAGE: 'its latest health check passed, though in another language than the one you chose in '
                   'Settings, and no channel with a better check was free',
    TIER_FAILED: 'its latest health check failed, and no channel with a better one was free',
    TIER_NO_PICTURE: 'its latest health check found no picture, and no channel with one was free',
    TIER_KEPT_OFF: 'nothing else showing the program had a connection free, although you kept it off this game',
}


def globally_enabled(cfg: dict) -> bool:
    return bool(cfg.get('recording', {}).get('move_when_account_full', True))


def move_source(cfg: dict, profile=None, recording=None) -> tuple:
    """(level, allowed): which setting decides whether this recording may move, and its
    answer. Tri-state columns are tested with `is not None` - False is an answer."""
    if recording is not None and recording.move_when_account_full is not None:
        return LEVEL_RECORDING, bool(recording.move_when_account_full)
    if profile is not None and profile.move_when_account_full is not None:
        return LEVEL_PROFILE, bool(profile.move_when_account_full)
    return LEVEL_GLOBAL, globally_enabled(cfg)


def move_allowed(cfg: dict, profile=None, recording=None) -> bool:
    return move_source(cfg, profile, recording)[1]


LEVEL_WORDS = {LEVEL_RECORDING: 'set on this recording', LEVEL_PROFILE: 'from its profile',
               LEVEL_GLOBAL: 'from the global setting'}

#: Why a waiting start did not move, said once in its deferral event.
NOTE_NO_LISTING = ('It cannot move to another channel: it has no guide listing to find the same '
                   'program by.')
NOTE_NONE_FREE = ('No other channel showing this program is on an account with a connection '
                  'free, so it waits here.')


def note_turned_off(level: str) -> str:
    return f'Moving to another channel when the account is full is off ({LEVEL_WORDS[level]}).'


def has_program(rec) -> bool:
    """Whether a recording carries the program snapshot a move matches other listings by."""
    return bool(rec.program_title) and rec.program_start_time is not None


def describe(level: str, allowed: bool, program: bool = True) -> str:
    """The setting in words, for the recording page. `program` is has_program()."""
    if allowed and not program:
        return ('Waits for a connection on this channel (it has no guide listing to find the '
                'same program on another channel by)')
    what = ('Moves to another channel with the same program' if allowed
            else 'Waits for a connection on this channel')
    return f'{what} ({LEVEL_WORDS[level]})'


def parse_choice(raw):
    """A form's tri-state value: '' = None (use the next level up), '1' = True, '0' = False.
    Raises ValueError for anything else."""
    raw = (raw or '').strip()
    if raw == '':
        return None
    if raw in ('1', '0'):
        return raw == '1'
    raise ValueError('The "if the account is full" choice must be blank, 1 or 0.')


def health_tier(latest_test, want='') -> int:
    """`latest_test` is the channel's latest ChannelTest (routes.channel_tests.
    latest_tests_by_channel) or None. A canceled test, and one still running (written FAILED
    until it ends, with no test_ended_at), say nothing about the feed yet, so they read as
    untested. `want` is audio_language.wanted(), read once by the caller."""
    from .audio_language import in_another
    from .test_lookup import no_picture
    if (latest_test is None or latest_test.status == TEST_STATUS_CANCELLED
            or latest_test.test_ended_at is None):
        return TIER_UNTESTED
    if latest_test.status == TEST_STATUS_COMPLETED:
        if no_picture(latest_test):
            return TIER_NO_PICTURE
        return TIER_LANGUAGE if in_another(latest_test, want) else TIER_PASSED
    return TIER_FAILED


def health_tiers(channel_ids) -> dict:
    """{channel_id: tier} by each one's latest check that counts, a fixed number of queries. A
    check of a PPV, event or team channel outside its game says nothing about how good it is, so
    it moves the channel nowhere (DESIGN-sports-data.md 20.3) - but the language it measured is a
    fact about the channel at any hour, so that one is still set back for it."""
    from .audio_language import other_ids, wanted
    from .test_lookup import latest_tests_by_channel
    ids = [c for c in channel_ids if c is not None]
    latest, want = latest_tests_by_channel(ids, counted_only=True), wanted()
    tiers = {c: health_tier(latest.get(c), want) for c in ids}
    other = other_ids(c for c, tier in tiers.items() if tier == TIER_UNTESTED) if want else ()
    tiers.update(dict.fromkeys(other, TIER_LANGUAGE))
    return tiers


def _same_episode(a: str, b: str) -> bool:
    # One provider leaving the episode out is not a different program.
    return not a or not b or a == b


_WORD = re.compile(r'\w+', re.UNICODE)


def same_program_channel_ids(rec) -> set:
    """The channels, other than its own, whose guide lists this recording's program: the same
    title and episode (program_titles.title_key) starting at the same moment. Empty for a
    recording with no program snapshot. A guide is a provider channel's (dev/changelog/2039),
    so each answer is the row such a channel shows as, its lead carrier, and never another
    row of the recording's own stream. Two queries, the first narrowed in SQL by the title's
    longest word (start_time alone matches ~18,500 rows at 8 pm on a prod-sized guide)."""
    from .database import EPGEntry
    from .provider_channels import lead_rows, of_rows
    from .program_titles import strip_marks, title_key
    if not has_program(rec):
        return set()
    tkey = title_key(rec.program_title)
    episode = title_key(rec.program_sub_title)
    q = db.session.query(EPGEntry.provider_channel_id, EPGEntry.title, EPGEntry.sub_title).filter(
        EPGEntry.start_time == rec.program_start_time)
    words = _WORD.findall(strip_marks(rec.program_title))
    if words:
        longest = max(words, key=len)
        escaped = longest.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        q = q.filter(EPGEntry.title.ilike(f'%{escaped}%', escape='\\'))
    own = {rec.provider_channel_id, of_rows([rec.channel_id]).get(rec.channel_id)}
    streams = {pc_id for pc_id, title, sub_title in q.all()
               if pc_id not in own and title_key(title) == tkey
               and _same_episode(episode, title_key(sub_title))}
    return {ch.id for ch in lead_rows(streams).values()} - {rec.channel_id}


def start_candidates(rec, full_account_id: int, cfg: dict) -> list:
    """[(Channel, tier)] a SCHEDULED single-channel recording whose account `full_account_id`
    has no connection right now may move to at start, best first. Every one is on an account
    with a recording seat free now, shares no login with the full account, carries no other
    live recording, is not hidden and is not on a failing streak, and for a game is not one "Use PPV, event and
    team channels" leaves out nor one whose latest check found no picture. A channel a person kept
    off the game comes after every other, as TIER_KEPT_OFF; one kept off on that account's copy
    alone gives way to another account's (channel_avoids.stand_ins()). Advisory, like every seat
    read outside connection_limits' lock: the caller still has to take the seat. One that passed
    the recording's own check just before its start goes ahead of the ones not set back
    (event_channels.passed_before_start())."""
    from . import connection_limits as connlim
    from .account_links import login_siblings
    from .channel_avoids import kept_off_listings, stand_ins, tried_last
    from .channel_groups import DEFAULT_FAILING_STREAK_THRESHOLD, effective_score, is_streaking
    from .database import Channel, Recording, REC_STATUS_IN_PROGRESS
    from .duplicate_streams import row_key
    from .event_channels import passed_before_start
    from .recording_copies import kept_off_for, like_marked_for
    from .sports_match import left_off_channel_ids, recording_event
    from .test_lookup import no_picture_ids
    ids = same_program_channel_ids(rec)
    if not ids:
        return []
    near = {full_account_id} | set(login_siblings([full_account_id]).get(full_account_id, {}))
    channels = Channel.query.filter(Channel.id.in_(ids)).all()
    event = recording_event(rec)
    copy_kept = set()
    if event is not None:
        swaps = stand_ins((event.id, ch.id) for ch in channels)
        channels = [swaps.get((event.id, ch.id), ch) for ch in channels]
        copy_kept = kept_off_for(rec)
    channels = [ch for ch in channels if ch.account_id not in near and not ch.hidden]
    game = bool(channels) and event is not None
    if game:
        # A game is never moved to a channel games are not taken from.
        left = left_off_channel_ids([ch.id for ch in channels])
        channels = [ch for ch in channels if ch.id not in left]
    if game:
        # Nor to one that sends sound and no picture, unless its own is one.
        without = no_picture_ids([ch.id for ch in channels] + [rec.channel_id])
        channels = [ch for ch in channels if ch.id not in without]
    streak = cfg.get('channel_testing', {}).get('failing_streak_threshold',
                                                DEFAULT_FAILING_STREAK_THRESHOLD)
    channels = [ch for ch in channels if not is_streaking(ch, streak)]
    if not channels:
        return []
    live = {cid for (cid,) in db.session.query(Recording.channel_id).filter(
        Recording.status == REC_STATUS_IN_PROGRESS, Recording.id != rec.id,
        Recording.channel_id.in_([ch.id for ch in channels]))}
    channels = [ch for ch in channels if ch.id not in live]
    full = connlim.accounts_without_free_recording_slot({ch.account_id for ch in channels})
    channels = [ch for ch in channels if ch.account_id not in full]
    tiers = health_tiers([ch.id for ch in channels])
    listings = kept_off_listings(rec.program_start_time, rec.program_start_time)
    tiers.update({ch.id: TIER_KEPT_OFF for ch in channels if ch.id in copy_kept
                  or (ch.provider_channel_id, rec.program_start_time) in listings})
    like = like_marked_for(rec, channels, cfg) if game else frozenset()
    ahead = passed_before_start(rec) if game else frozenset()
    ahead = {ch.id for ch in channels if row_key(ch) in ahead and tiers[ch.id] not in (TIER_KEPT_OFF, TIER_LANGUAGE)}
    tiers.update(dict.fromkeys(ahead, TIER_PASSED))
    channels.sort(key=lambda ch: (tiers[ch.id] == TIER_KEPT_OFF, tried_last(ch) or ch.id in like,
                                  ch.id not in ahead, tiers[ch.id], -effective_score(ch), ch.id))
    return [(ch, tiers[ch.id]) for ch in channels]
