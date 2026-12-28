"""Recording from a ChannelBin TV, and watching recordings on one (dev/docs/DESIGN-own-player.md
14, dev/changelog/2321). The routes are in app/routes/player_api.py.

Nothing here owns a fact. What a Record press may create is the planners' answer
(app/record_plan.py, the ones the website's Record, the bulk schedule and rules use); which
recordings there are is the Recording rows; whether and how a file plays is app/playback.py,
told what this TV can decode; a file's storage and every way it can fail is
playback.open_for_playback(); a play through the pipeline is app/preview.py's own session, one
per TV. This module turns each into what a TV is told, and holds the two questions that are
new: what a login's two switches allow, and what a recording a login made means for its
stream limit (it is one of the login's streams while it captures, output_feed.login_recordings()).

An answer never touches a recording's file unless a person pressed OK on that recording
(play()): a finished file may be on storage that is asleep.
"""
import logging
import math
import threading
from datetime import datetime, timedelta
from typing import Optional

from . import db, output_feed, playback, preview
from .database import (
    EPGEntry, REC_STATUS_ABORTED, REC_STATUS_ANALYZING, REC_STATUS_COMPLETED,
    REC_STATUS_CONCATENATING, REC_STATUS_CONVERTING, REC_STATUS_FAILED, REC_STATUS_IN_PROGRESS,
    REC_STATUS_PAUSED, REC_STATUS_RETRYING, REC_STATUS_SCHEDULED, RECORDING_SOURCE_TV,
    WINDOW_OPEN_STATUSES, Recording,
)
from .fmt_utils import counted
from .tz_utils import format_local

log = logging.getLogger(__name__)

#: The most digits an id in a request body may have (routes/player_api.py bounds its
#: query-string ids the same way): SQLite refuses a longer number with an error, not an answer.
_ID_DIGITS = 12
#: Held from the count of a login's recordings to the recording that count allowed (record()).
_record_lock = threading.Lock()

NO_RECORD = 'TVs on this login may not record. Whoever runs this ChannelBin can turn it on.'
NO_WATCH = 'TVs on this login may not watch recordings. Whoever runs this ChannelBin can turn it on.'
NO_RECORDING = 'No such recording.'
NOT_YOURS = 'Only a recording made from a TV on this login can be taken back here.'
NOTHING_TO_RECORD = 'Nothing on this channel can be recorded right now.'

#: How many finished recordings one answer lists, and the most a TV may ask for.
FINISHED_PAGE = 50
FINISHED_PAGE_MAX = 200
#: The most codec names a TV's decoder list keeps of each kind, and the longest one.
DECODERS_MAX = 40
DECODER_NAME_MAX = 24

#: A recording's state as a TV draws it. Every Recording.status is named.
STATE_SCHEDULED = 'scheduled'
STATE_RECORDING = 'recording'
STATE_PAUSED = 'paused'
STATE_RETRYING = 'retrying'
STATE_FINISHING = 'finishing'
STATE_FINISHED = 'finished'
STATE_FAILED = 'failed'
STATE_STOPPED = 'stopped'
_STATES = {
    REC_STATUS_SCHEDULED: (STATE_SCHEDULED, 'Scheduled.'),
    REC_STATUS_IN_PROGRESS: (STATE_RECORDING, 'Recording now.'),
    REC_STATUS_PAUSED: (STATE_PAUSED, 'Recording, paused.'),
    REC_STATUS_RETRYING: (STATE_RETRYING, 'Recording. The stream dropped and it is waiting to try again.'),
    REC_STATUS_CONCATENATING: (STATE_FINISHING, 'Its final file is being made.'),
    REC_STATUS_ANALYZING: (STATE_FINISHING, 'Its final file is being checked.'),
    REC_STATUS_CONVERTING: (STATE_FINISHING, 'Its final file is being converted.'),
    REC_STATUS_COMPLETED: (STATE_FINISHED, ''),
    REC_STATUS_FAILED: (STATE_FAILED, 'It failed. What was captured may still play.'),
    REC_STATUS_ABORTED: (STATE_STOPPED, 'It was stopped before it finished.'),
}
_FINISHING = (REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING)

#: What cancel() may do to a recording, by what the recording is (cancel_kind()).
CANCEL_SCHEDULED = 'scheduled'      # taken off the schedule: the row goes
CANCEL_RUNNING = 'running'          # stopped, keeping or deleting what was captured
CANCEL_NONE = ''


#: What a TV that is not told whole reasons gets in place of a sentence written for the owner,
#: by HTTP status: the planners' and the file rules' own sentences can name an account, another
#: recording, a folder or a file's path.
PLAIN_REFUSALS = {
    400: 'That cannot be done.',
    404: 'That is no longer there.',
    409: 'That cannot be done right now.',
    410: 'Its file is gone.',
    500: 'ChannelBin could not do that. Try again in a moment.',
    503: 'Its storage is not answering. Try again in a moment.',
}
PLAIN_REFUSAL_OTHER = 'That cannot be done right now.'


class Refused(Exception):
    """A request the player API answers with `message` and `status`. `extra` joins the body.
    `owners` says the sentence was written for the owner (a planner's, a file rule's): the
    route sends it only to a TV that is told whole reasons, and `plain` to every other."""

    def __init__(self, message: str, status: int = 409, owners: bool = False, **extra):
        super().__init__(message)
        self.message, self.status, self.owners, self.extra = message, status, owners, extra

    @property
    def plain(self) -> str:
        return PLAIN_REFUSALS.get(self.status, PLAIN_REFUSAL_OTHER)


# ── What a login may do ────────────────────────────────────────────────────────────────────

def may_record(login) -> None:
    if not login.can_record:
        raise Refused(NO_RECORD, 403)


def may_watch(login) -> None:
    if not login.can_watch_recordings:
        raise Refused(NO_WATCH, 403)


def capabilities_of(login) -> dict:
    """What `hello` tells a paired TV its login allows, so the app hides what it may not do.
    The routes are still the check."""
    return {'record': bool(login.can_record), 'recordings': bool(login.can_watch_recordings)}


# ── The TV's decoders ──────────────────────────────────────────────────────────────────────

def clean_decoders(data) -> tuple:
    """({'video': [...], 'audio': [...]}, '') from what a TV sent, or (None, why not). Names are
    ffprobe's codec names, lower case; anything that is not a short plain word refuses the
    whole list, so a broken app is seen and not half kept."""
    if not isinstance(data, dict):
        return None, '"decoders" must be an object with "video" and "audio" lists.'
    out = {}
    for kind in ('video', 'audio'):
        names = data.get(kind, [])
        if not isinstance(names, list) or len(names) > DECODERS_MAX:
            return None, f'"decoders.{kind}" must be a list of at most {DECODERS_MAX} codec names.'
        cleaned = []
        for name in names:
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > DECODER_NAME_MAX \
                    or not name.strip().replace('_', '').isalnum():
                return None, f'"decoders.{kind}" holds something that is not a codec name.'
            cleaned.append(name.strip().lower())
        out[kind] = sorted(set(cleaned))
    return out, ''


def decoders_of(device_id: int) -> Optional[playback.Decoders]:
    """What the TV said it can decode, or None when it has not said: it is then judged as a
    browser is, which errs toward the pipeline."""
    import json
    from .database import PlayerDevice
    raw = db.session.query(PlayerDevice.decoders).filter(PlayerDevice.id == device_id).scalar()
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return playback.Decoders(frozenset(data.get('video') or ()), frozenset(data.get('audio') or ()))
    except (ValueError, AttributeError, TypeError):
        log.warning('Player API: device %d holds a decoder list that cannot be read; judged as a '
                    'browser is until its TV says again', device_id)
        return None


# ── Record: what can be recorded, and recording it ─────────────────────────────────────────

def _row_of(cfg, login, feed_id: int):
    return next((row for row in output_feed.catalog(cfg, login=login) if row.feed_id == feed_id), None)


def _group_id_of(row) -> Optional[int]:
    from .database import ChannelGroup
    return row.row.id if isinstance(row.row, ChannelGroup) else None


def _entry_for(row, program_id, now: datetime):
    """The listing a Record press on `row` is about: the one `program_id` names when it is this
    row's, else what is on now, else what is on next. None for none."""
    pc_id = row.listings_provider_channel_id
    if pc_id is None:
        return None
    if program_id is not None:
        entry = db.session.get(EPGEntry, program_id)
        if entry is None or entry.provider_channel_id != pc_id or entry.stop_time <= now:
            return None
        return entry
    on_now = (EPGEntry.query.filter(EPGEntry.provider_channel_id == pc_id, EPGEntry.start_time <= now,
                                    EPGEntry.stop_time > now)
              .order_by(EPGEntry.start_time.desc()).first())
    if on_now is not None:
        return on_now
    return (EPGEntry.query.filter(EPGEntry.provider_channel_id == pc_id, EPGEntry.start_time > now)
            .order_by(EPGEntry.start_time).first())


def _game_of(row, entry, play, now: datetime) -> Optional[int]:
    """The game (SportsEvent id) a Record press on `row` could record: the one its play is on,
    a sports channel's game now, or the one the guide matched the listing to."""
    if play is not None and play.event_id is not None:
        return play.event_id
    if row.kind == output_feed.KIND_SPORTS:
        return None     # with no play there is no game picked yet; the play's own answer is the one
    if entry is None:
        return None
    from .database import SPORTS_MATCH_STRONG, SportsMatch
    from .sports_match import _live_matches
    match = (_live_matches().filter(SportsMatch.provider_channel_id == entry.provider_channel_id,
                                    SportsMatch.program_start_time == entry.start_time,
                                    SportsMatch.strength == SPORTS_MATCH_STRONG)
             .order_by(SportsMatch.id).first())
    return match.event_id if match is not None else None


def _lists_game(row, event_id: int, now: datetime) -> bool:
    """Whether `row`'s guide has a listing, not over yet, that is matched strongly to this game:
    the game record-options offers for a later program (`program`), which a Record press names
    by the game's id alone."""
    pc_id = row.listings_provider_channel_id
    if pc_id is None or row.kind == output_feed.KIND_SPORTS:
        return False
    from .database import SPORTS_MATCH_STRONG, SportsMatch
    from .sports_match import _live_matches
    starts = [m.program_start_time for m in
              _live_matches().filter(SportsMatch.provider_channel_id == pc_id,
                                     SportsMatch.event_id == event_id,
                                     SportsMatch.strength == SPORTS_MATCH_STRONG).all()]
    if not starts:
        return False
    return db.session.query(EPGEntry.id).filter(
        EPGEntry.provider_channel_id == pc_id, EPGEntry.start_time.in_(starts),
        EPGEntry.stop_time > now).first() is not None


def _line(start: datetime, stop: datetime, channel: str, now: datetime, tz, h24) -> str:
    from .tz_utils import to_local
    day = ('Today' if to_local(start, tz).date() == to_local(now, tz).date()
           else format_local(start, 'weekday_monthday', tz=tz, h24=h24))
    return (f'{day} {format_local(start, "clock", tz=tz, h24=h24)} - '
            f'{format_local(stop, "clock", tz=tz, h24=h24)} on {channel}')


def _warning_lines(plan: dict, whole: bool) -> list:
    """A plan's warnings as sentences. The planner's own name accounts and other recordings,
    which is the owner's to read; anyone else is told what kind of warning it is."""
    warnings = plan.get('warnings') or {}
    if whole:
        return [w['message'] for w in warnings.values() if isinstance(w, dict) and w.get('message')]
    out = []
    if 'connection_limit_warning' in warnings:
        out.append('Another recording is set for the same time, and there may not be a connection '
                   'for both.')
    elif 'overlap_warning' in warnings:
        out.append('Another recording is set for the same time.')
    if 'account_block_warning' in warnings:
        out.append('The connection this would use is set aside at that time.')
    return out


class _Option:
    """One thing Record offers, planned: the plan the create path takes its arguments from."""

    def __init__(self, what: str, option_id: str, plan: dict, event_id: Optional[int] = None,
                 entry=None, window: Optional[tuple] = None):
        self.what, self.id, self.plan, self.event_id, self.entry = what, option_id, plan, event_id, entry
        if window is not None:
            # A game's own times, where the league's answer moves them off the listing's.
            plan['_create']['start_utc'], plan['_create']['stop_utc'] = window
        args = plan['_create']
        self.start, self.stop = args['start_utc'], args['stop_utc']
        self.verdict = plan['verdict']

    def view(self, whole: bool, now: datetime, tz, h24, default: bool) -> dict:
        plan = self.plan
        return {'what': self.what, 'id': self.id, 'title': plan.get('title') or plan.get('name') or '',
                'sub_title': plan.get('sub_title') or '',
                'line': _line(self.start, self.stop, plan.get('group_name') or plan.get('channel_name') or '',
                              now, tz, h24),
                'start': _utc(self.start), 'stop': _utc(self.stop),
                'starts_now': self.start <= now + timedelta(minutes=1),
                'verdict': self.verdict, 'warnings': _warning_lines(plan, whole), 'default': default}


def _utc(when: Optional[datetime]) -> Optional[str]:
    from .player_api import utc_text
    return utc_text(when)


def _plan_program(cfg, entry, group_id) -> dict:
    from .record_plan import _plan_bulk_schedule
    return _plan_bulk_schedule([(entry.id, group_id)], 'default', cfg)[0]


def _held_for(entry) -> Optional[Recording]:
    """The recording that already holds `entry`, scheduled or capturing."""
    return (Recording.query
            .filter(Recording.source_provider_channel_id == entry.provider_channel_id,
                    Recording.program_start_time == entry.start_time,
                    Recording.status.in_((REC_STATUS_SCHEDULED,) + WINDOW_OPEN_STATUSES))
            .order_by(Recording.id).first())


def _options(cfg, row, entry, event_id, group_id) -> tuple:
    """([_Option], held Recording or None, why there is nothing when there is nothing)."""
    from .record_plan import BULK_SKIP, _plan_event_schedule
    found, held, why = [], None, ''
    game_entry_id = None
    if event_id is not None:
        from . import sports_view
        payload, status = sports_view.record_offer(event_id, cfg)
        if status == 200 and payload.get('epg_id') is not None:
            game_entry = db.session.get(EPGEntry, payload['epg_id'])
            if game_entry is not None:
                plan = _plan_program(cfg, game_entry, payload.get('group_id'))
                if plan['verdict'] != BULK_SKIP and plan.get('_create'):
                    from .record_plan import game_mark
                    from .sports_follow import record_window
                    mark, _why = game_mark(event_id, game_entry, plan['_create']['channel_id'],
                                           plan['_create']['profile_id'], plan['_create']['start_utc'],
                                           plan['_create']['stop_utc'])
                    window = (record_window(mark.tsdb_id, game_entry, plan['_create']['profile_id'])
                              if mark is not None and mark.tsdb_id is not None else None)
                    found.append(_Option('game', f'g:{event_id}', plan, event_id, game_entry, window))
                    game_entry_id = game_entry.id
                else:
                    held = held or _held_for(game_entry)
                    why = plan.get('reason') or why
        elif status == 200 and payload.get('program') is not None:
            program = payload['program']
            start = datetime.strptime(program['start_time'], '%Y-%m-%dT%H:%M:%S')
            stop = datetime.strptime(program['stop_time'], '%Y-%m-%dT%H:%M:%S')
            plan = _plan_event_schedule(program['channel_id'], program['title'], start, stop, 'default', cfg)
            if plan['verdict'] != BULK_SKIP and plan.get('_create'):
                found.append(_Option('game', f'g:{event_id}', plan, event_id))
            else:
                why = plan.get('reason') or why
        else:
            why = (payload.get('error') or '').replace(' Reload the page to see it.', '') or why
    if entry is not None and entry.id != game_entry_id:
        plan = _plan_program(cfg, entry, group_id)
        if plan['verdict'] != BULK_SKIP and plan.get('_create'):
            found.append(_Option('program', f'p:{entry.id}', plan, entry=entry))
        else:
            held = held or _held_for(entry)
            why = why or plan.get('reason') or ''
    return found, held, why


def _limit_problem(login, option: '_Option') -> str:
    """Why this login may not make `option`: it would run more of the login's own recordings
    at once than the login may play streams. '' when it may. A recording is never held back
    once it is scheduled, so the limit is asked here, when it is asked for."""
    overlapping = (Recording.query
                   .filter(Recording.made_by_login_id == login.feed_login_id,
                           Recording.status.in_((REC_STATUS_SCHEDULED,) + WINDOW_OPEN_STATUSES),
                           Recording.start_time < option.stop, Recording.stop_time > option.start)
                   .order_by(Recording.start_time).all())
    if len(overlapping) + 1 <= login.max_streams:
        return ''
    other = overlapping[0]
    return (f'This login plays {counted(login.max_streams, "stream")} at a time, and "{other.name}" '
            f'records until {format_local(other.stop_time, "clock")}. A recording counts as one of '
            'its streams while it records.')


def _takes_play(login, option: '_Option', play, now: datetime) -> str:
    """What recording `option` now would do to the play it was asked from, as the sentence the
    prompt shows, or '' when the play is not touched. Two causes, asked in the order they bind:
    the login's stream limit (the recording is one of its streams), then the seat question the
    recording's start will ask (connection_limits.seat_standing())."""
    if play is None or not play.live or option.start > now + timedelta(minutes=1):
        return ''
    most = login.max_streams
    streams = len(output_feed.login_plays(login.feed_login_id)) + len(output_feed.login_recordings(login.feed_login_id))
    # Recording the very channel row this play is on keeps the picture: the play carries on
    # from the recording's file (output_feed's hand-over, DESIGN-shared-connection.md 9).
    channel_id = option.plan['_create']['channel_id']
    same = channel_id is not None and play.channel_id == channel_id
    if streams + 1 > most:
        if same:
            return (f'This login plays {counted(most, "stream")} at a time. The picture carries on '
                    'from the recording after a short break, and while it records you can watch '
                    'no other channel.')
        return (f'This login plays {counted(most, "stream")} at a time. While this records you can '
                'watch the recording, and no other channel.')
    from . import connection_limits
    from .database import Channel
    account_id = (db.session.query(Channel.account_id)
                  .filter(Channel.id == channel_id).scalar())
    if account_id is None or play.carrier_account_id != account_id:
        return ''
    standing = connection_limits.seat_standing([account_id], 'recording').get(account_id)
    if standing == connection_limits.SEAT_BY_CUTTING_VIEWER:
        if same:
            return ('Recording this uses the connection you are watching on. The picture carries '
                    'on from the recording after a short break.')
        return ('Recording this uses the connection you are watching on. The recording can be '
                'watched while it records.')
    if standing in (connection_limits.SEAT_FREE, connection_limits.SEAT_BY_PAUSING_PICTURE,
                    connection_limits.SEAT_NONE):
        return ''
    raise ValueError(f'unknown seat standing {standing!r}')


def record_options(cfg, device, feed_id: int, whole: bool, program_id=None, play=None,
                   now: Optional[datetime] = None, game_id=None) -> dict:
    """What a Record press on `feed_id` offers this TV, each already planned. `play` is the
    TV's own play the press came from, or None for one from the channel list. `game_id` is a game
    on an Up next channel's row, the one thing such a channel has to record. Raises Refused."""
    login = device.login
    may_record(login)
    now = now or datetime.utcnow()
    row = _row_of(cfg, login, feed_id)
    if row is None:
        raise Refused('No such channel on this TV.', 404)
    if game_id is not None:
        _coming_game(cfg, login, row, game_id, now)
        found, held, why = _options(cfg, row, None, game_id, None)
        return _offer(login, found, held or (None if found else _held_for_game(game_id, now)), why, whole, play, now)
    if row.kind in (output_feed.KIND_UP_NEXT, output_feed.KIND_PIP):
        raise Refused(NOTHING_TO_RECORD, 409)
    if row.kind not in (output_feed.KIND_CHANNEL, output_feed.KIND_GROUP, output_feed.KIND_SPORTS,
                        *output_feed.DYNAMIC_KINDS):
        raise ValueError(f'unknown feed row kind {row.kind!r}')
    entry = _entry_for(row, program_id, now)
    if program_id is not None and entry is None:
        raise Refused('That program is no longer in the guide for this channel.', 404)
    found, held, why = _options(cfg, row, entry, _game_of(row, entry, play, now), _group_id_of(row))
    return _offer(login, found, held, why, whole, play, now)


def _coming_game(cfg, login, row, game_id: int, now: datetime) -> None:
    """Raises Refused unless `row` is an Up next channel showing this game: a TV may record the games
    its own channels list, and no other by its id."""
    from .player_games import NOT_COMING, on_channel
    if row.kind != output_feed.KIND_UP_NEXT:
        raise Refused('Only an Up next channel has games to pick.', 400)
    if on_channel(cfg, login, row.feed_id, game_id, now) is None:
        raise Refused(NOT_COMING, 404)


def _held_for_game(event_id: int, now: datetime) -> Optional[Recording]:
    """The recording that already holds a game, scheduled or capturing."""
    from .database import SportsEvent
    from .sports_view import _held_by_event
    from .tz_utils import get_display_tz, is_24h
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return None
    main = (_held_by_event([event], now, get_display_tz(), is_24h()).get(event_id) or {}).get('main')
    held = db.session.get(Recording, main['id']) if main is not None else None
    return held if held is not None and held.status in (REC_STATUS_SCHEDULED,) + WINDOW_OPEN_STATUSES else None


def _offer(login, found, held, why: str, whole: bool, play, now: datetime) -> dict:
    """_options()' answer as the TV gets it. Raises Refused when there is nothing."""
    from .tz_utils import get_display_tz, is_24h
    tz, h24 = get_display_tz(), is_24h()
    out = {'options': [o.view(whole, now, tz, h24, default=i == 0) for i, o in enumerate(found)]}
    if held is not None:
        out['held'] = {'recording': held.id, 'state': _STATES[held.status][0],
                       'line': ('Being recorded now' if held.status in WINDOW_OPEN_STATUSES
                                else f'Already scheduled, {format_local(held.start_time, "clock", tz=tz, h24=h24)}')}
    if not found and held is None:
        raise Refused(why or NOTHING_TO_RECORD, 409, owners=bool(why))
    for option, view in zip(found, out['options']):
        view['refused'] = _limit_problem(login, option)
        view['takes_this_play'] = bool(_takes_play(login, option, play, now))
        view['takes_text'] = _takes_play(login, option, play, now)
    return out


_VERDICT_RANK = {'ok': 0, 'warn': 1, 'hard': 2}


def record(cfg, device, data: dict, whole: bool, play=None) -> dict:
    """Make the recording option `data['id']` names, planned again from the id alone. `accept`
    lists the verdicts the viewer was shown and pressed Record over; a plan that is now worse
    creates nothing and answers 409 with the option as it stands. Raises Refused."""
    from .tz_utils import get_display_tz, is_24h
    login = device.login
    may_record(login)
    option_id, feed_id = data.get('id'), data.get('feed_id')
    if (not isinstance(option_id, str) or option_id[:2] not in ('p:', 'g:')
            or not option_id[2:].isdecimal() or len(option_id) - 2 > _ID_DIGITS):
        raise Refused('Send the "id" of an option from record-options.', 400)
    from .json_numbers import is_whole
    if not is_whole(feed_id):
        raise Refused('Send the "feed_id" the option was offered for.', 400)
    accept = data.get('accept') or []
    if not isinstance(accept, list) or any(not isinstance(a, str) or a not in _VERDICT_RANK for a in accept):
        raise Refused('"accept" must be a list of "warn" and "hard".', 400)
    now = datetime.utcnow()
    row = _row_of(cfg, login, feed_id)
    if row is None:
        raise Refused('No such channel on this TV.', 404)
    number = int(option_id[2:])
    if option_id.startswith('p:'):
        entry = _entry_for(row, number, now)
        if entry is None:
            raise Refused('That program is no longer in the guide for this channel.', 409)
        found, _held, why = _options(cfg, row, entry, None, _group_id_of(row))
    else:
        if row.kind == output_feed.KIND_UP_NEXT:
            _coming_game(cfg, login, row, number, now)
        elif (_game_of(row, _entry_for(row, None, now), play, now) != number
              and not _lists_game(row, number, now)):
            raise Refused('That game is not on this channel now.', 409)
        found, _held, why = _options(cfg, row, None, number, _group_id_of(row))
    option = next((o for o in found if o.id == option_id), None)
    if option is None:
        raise Refused(why or NOTHING_TO_RECORD, 409, owners=bool(why))
    tz, h24 = get_display_tz(), is_24h()
    # The count and the recording it allows are one step: presses sent together would each
    # count the login's recordings before any of them had made one, and all be let through.
    with _record_lock:
        return _record_counted(cfg, device, login, option, accept, whole, now, tz, h24)


def _record_counted(cfg, device, login, option: '_Option', accept, whole: bool, now: datetime, tz, h24) -> dict:
    """record() from the login's stream limit on, one press at a time (_record_lock)."""
    from .record_plan import create_for_person, game_mark
    refused = _limit_problem(login, option)
    if refused:
        raise Refused(refused, 409)
    allowed = max([_VERDICT_RANK[a] for a in accept] + [0])
    if _VERDICT_RANK[option.verdict] > allowed:
        raise Refused('This has a warning now. Read it and press Record again to go ahead.', 409,
                      option=option.view(whole, now, tz, h24, default=True))
    args = dict(option.plan['_create'])
    args.pop('entry', None)
    group_id = args.pop('group_id')
    mark, mark_why = game_mark(option.event_id, option.entry, args['channel_id'], args['profile_id'],
                               args['start_utc'], args['stop_utc'])
    if mark is None:
        raise Refused(mark_why, 409, owners=True)
    rec = create_for_person(cfg, option.event_id, mark, group_id=group_id, source=RECORDING_SOURCE_TV,
                            made_by=(login.feed_login_id, device.name), **args)
    log.info('Player API: the TV "%s" (login %s) scheduled recording %d "%s"', device.name,
             login.username, rec.id, rec.name)
    changed()
    starts = 'Recording' if rec.start_time <= now + timedelta(minutes=1) else 'Will record'
    return {'recording': recording_view(rec, login, tz, h24),
            'text': f'{starts} {option.plan.get("title") or rec.name} until '
                    f'{format_local(rec.stop_time, "clock", tz=tz, h24=h24)}.'}


# ── The recordings list ────────────────────────────────────────────────────────────────────

def cancel_kind(rec, login) -> str:
    """What this login's TV may take back of `rec`: only a recording its own login made from
    a TV, and only before its capture is over. Every status is named."""
    if rec.made_by_login_id is None or rec.made_by_login_id != login.feed_login_id:
        return CANCEL_NONE
    if rec.status == REC_STATUS_SCHEDULED:
        return CANCEL_SCHEDULED
    if rec.status in WINDOW_OPEN_STATUSES:
        return CANCEL_RUNNING
    if rec.status in _FINISHING + (REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED):
        return CANCEL_NONE
    raise ValueError(f'unknown recording status {rec.status!r}')


def _can_play(rec) -> tuple:
    """(whether OK on it plays something, why not). From the row alone: a FAILED or ABORTED
    row's kept file is found out at the press, never here."""
    status = rec.status
    if status == REC_STATUS_SCHEDULED:
        return False, 'It has not started.'
    if status in WINDOW_OPEN_STATUSES:
        return True, ''
    if status in _FINISHING:
        return False, 'Its final file is being made now. It plays once that is done.'
    if status == REC_STATUS_COMPLETED:
        return (True, '') if rec.output_path else (False, 'It has no file.')
    if status in (REC_STATUS_FAILED, REC_STATUS_ABORTED):
        return (True, '') if rec.output_path else (False, 'Nothing of it was kept.')
    raise ValueError(f'unknown recording status {status!r}')


def recording_view(rec, login, tz, h24) -> dict:
    """One recording as a TV lists it, from its row and nothing else."""
    state, text = _STATES[rec.status]
    can_play, why_not = _can_play(rec)
    channel = ''
    if rec.group is not None:
        channel = rec.group.name
    elif rec.channel is not None:
        channel = rec.channel.name
    length = rec.recorded_duration_seconds
    if not length and rec.status in WINDOW_OPEN_STATUSES + (REC_STATUS_SCHEDULED,):
        length = max(0.0, (rec.stop_time - rec.start_time).total_seconds())
    if state == STATE_FINISHED:
        text = f'Recorded {format_local(rec.start_time, "monthday_time", tz=tz, h24=h24)}.'
    elif state == STATE_SCHEDULED:
        text = f'Scheduled for {format_local(rec.start_time, "weekday_time", tz=tz, h24=h24)}.'
    elif state == STATE_RECORDING:
        text = f'Recording now, until {format_local(rec.stop_time, "clock", tz=tz, h24=h24)}.'
    return {'id': rec.id, 'title': rec.program_title or rec.name, 'sub_title': rec.program_sub_title or '',
            'name': rec.name, 'channel': channel, 'start': _utc(rec.start_time), 'stop': _utc(rec.stop_time),
            'length_seconds': round(length, 1) if length else None,
            'state': state, 'text': text, 'can_play': can_play, 'why_not': why_not,
            'cancel': cancel_kind(rec, login),
            'from_tv': rec.made_by_device or ''}


def recordings(login, finished_limit=FINISHED_PAGE, before_id=None) -> dict:
    """The household's recordings as three lists: capturing now, finished (newest first, a
    page at a time, `before_id` the last id of the page before), and scheduled (soonest
    first). A login that may watch sees every recording (DESIGN-own-player.md 14.6). Three
    queries and the rows' channels; no file is touched."""
    from sqlalchemy.orm import joinedload
    from .tz_utils import get_display_tz, is_24h
    may_watch(login)
    tz, h24 = get_display_tz(), is_24h()
    base = Recording.query.options(joinedload(Recording.channel), joinedload(Recording.group))
    now_rows = (base.filter(Recording.status.in_(WINDOW_OPEN_STATUSES + _FINISHING))
                .order_by(Recording.start_time.desc()).all())
    done = base.filter(Recording.status.in_((REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED)))
    if before_id is not None:
        done = done.filter(Recording.id < before_id)
    limit = max(1, min(int(finished_limit), FINISHED_PAGE_MAX))
    done_rows = done.order_by(Recording.id.desc()).limit(limit + 1).all()
    scheduled = (base.filter(Recording.status == REC_STATUS_SCHEDULED)
                 .order_by(Recording.start_time).limit(FINISHED_PAGE_MAX).all())

    def views(rows):
        return [recording_view(r, login, tz, h24) for r in rows]

    return {'version': version(), 'recording': views(now_rows), 'finished': views(done_rows[:limit]),
            'more_finished': len(done_rows) > limit, 'scheduled': views(scheduled)}


_version_lock = threading.Lock()
_changes = 0


def changed() -> None:
    """Something this module did changed the list (a Record, a cancel): every open event
    stream reads the version again shortly."""
    global _changes
    with _version_lock:
        _changes += 1
    from . import player_api
    player_api.catalog_may_have_changed()


def version() -> str:
    """A value that moves when the recordings list a TV draws would: how many recordings there
    are in each state, the newest id and this process's own changes. One grouped query."""
    import hashlib
    rows = (db.session.query(Recording.status, db.func.count(Recording.id), db.func.max(Recording.id))
            .group_by(Recording.status).all())
    text = repr(sorted((s, n, m) for s, n, m in rows)) + f'/{_changes}'
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# ── Playing one ────────────────────────────────────────────────────────────────────────────

def _kept_on_disk(rec) -> bool:
    # duplicated from app/routes/recordings.py::_kept_ts_on_disk - a route module's private
    # helper, and the one filesystem call a FAILED or ABORTED row's play needs at the press
    import os
    return bool(rec.output_path and rec.output_path.endswith('.ts') and os.path.exists(rec.output_path))


def _session_view(session, recording_id: int) -> dict:
    from .player_api import ROUTE_PREFIX
    base = f'{ROUTE_PREFIX}/recordings/{recording_id}/hls/{session.id}'
    return {'kind': 'hls', 'session': session.id, 'url': f'{base}/index.m3u8',
            'landed': round(session.offset + (session.capture.base if session.capture else 0.0), 1),
            'transcode_audio': session.transcode_audio}


def play(cfg, device, recording_id: int, data: dict) -> dict:
    """Start playing a recording on this TV from `offset` seconds, or from `"live"` for one
    still capturing. The one place a recording's file is opened for a TV, and only because a
    person pressed OK on it: it wakes the storage, proves the file is there and answers how to
    play it. A skip in a pipeline play is this again with a new offset. Raises Refused."""
    login = device.login
    may_watch(login)
    rec = db.session.get(Recording, recording_id)
    if rec is None:
        raise Refused(NO_RECORDING, 404)
    raw = data.get('offset', 0)
    live = raw == 'live'
    if live:
        offset = 0.0
    elif isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < 0:
        raise Refused('"offset" must be 0 or more seconds, or "live".', 400)
    else:
        offset = float(raw)
    decoders = decoders_of(device.id)
    owner = preview.tv_owner(device.id)
    if rec.status in WINDOW_OPEN_STATUSES:
        return _play_capture(cfg, rec, offset, live, decoders, owner)
    from . import capture_readers
    capture_readers.recording_ended(rec.id)
    if rec.status in _FINISHING:
        raise Refused('Its final file is being made from the captured segments now.', 409)
    if rec.status == REC_STATUS_SCHEDULED:
        raise Refused('It has not started.', 409)
    if rec.status not in (REC_STATUS_COMPLETED, REC_STATUS_FAILED, REC_STATUS_ABORTED):
        raise ValueError(f'unknown recording status {rec.status!r}')
    kept = _kept_on_disk(rec) if rec.status != REC_STATUS_COMPLETED else False
    try:
        opened = playback.open_for_playback(rec, cfg, kept_source_on_disk=kept)
    except playback.PlaybackRefused as exc:
        raise Refused(exc.message, exc.status, owners=True)
    o = playback.offer(rec, kept_source_on_disk=True, decoders=decoders)
    duration = rec.recorded_duration_seconds
    out = {'recording': rec.id, 'duration': duration, 'opened_seconds': round(opened['seconds'], 1),
           'video': o.video_codec, 'audio': o.audio_codec}
    if o.native:
        # The file itself, over Range requests: the TV's own player seeks in it.
        from .player_api import ROUTE_PREFIX
        preview.stop_owner(owner, preview.REASON_REPLACED)
        _grant_file(device.id, rec.id)
        return {**out, 'kind': 'file', 'url': f'{ROUTE_PREFIX}/recordings/{rec.id}/file',
                'mimetype': playback.mimetype_for(opened['path'])}
    if not o.pipeline:
        raise Refused(o.reason or 'This recording has no file this TV can play.', 409)
    if duration and offset >= duration:
        raise Refused('That is past the end of the recording.', 400)
    acodec = (rec.recorded_audio_codec or '').lower()
    transcode = bool(acodec) and (acodec not in decoders.audio if decoders is not None
                                  else preview.audio_needs_transcode(acodec))
    try:
        session = preview.start_file_playback(rec.id, rec.name, opened['path'], offset,
                                              transcode_audio=transcode,
                                              interlaced=rec.recorded_interlaced, owner=owner)
    except preview.PreviewRefused as exc:
        raise Refused(exc.message, exc.status, owners=True)
    return {**out, **_session_view(session, rec.id)}


def _play_capture(cfg, rec, offset: float, live: bool, decoders, owner: str) -> dict:
    """A recording in its capture window, from `offset` of what has been captured or from its
    live edge: the website's own answer (routes/recordings.py::_start_capture_playback), for a
    TV's slot and a TV's decoders."""
    from .concatenator import joinable_segments
    from .recorder import get_state
    segments = sorted(rec.segments, key=lambda s: s.segment_number)
    vcodec = playback.capture_codecs(segments)[0]
    o = playback.offer(rec, capture_video_codec=vcodec, decoders=decoders)
    if not o.capture:
        raise Refused(o.reason or 'This recording has nothing to play.', 409)
    state = get_state(rec.id) if rec.status == REC_STATUS_IN_PROGRESS else None
    spans = playback.capture_timeline(joinable_segments(segments), datetime.utcnow(),
                                      state.current_segment_num if state else None)
    if not spans:
        raise Refused('Nothing has been captured yet.', 409)
    captured = spans[-1].end
    position = offset
    if live:
        position = captured if state is not None else max(0.0, captured - playback.LIVE_SNAP_SECONDS)
    resolved = playback.resolve_capture_position(spans, position)
    if resolved is None and state is not None:
        raise Refused('The recording is starting a new segment, which has not written anything yet.', 409)
    if resolved is None:
        raise Refused('That is past what has been captured so far.', 400)
    span, at, at_live = resolved
    if at_live:
        at = max(0.0, span.length - playback.FOLLOW_FROM_END_SECONDS)
    seg = next(s for s in segments if s.segment_number == span.segment_number)
    acodec = (seg.probe_audio_codec or playback.capture_codecs(segments)[1] or '').lower()
    transcode = bool(acodec) and (acodec not in decoders.audio if decoders is not None
                                  else preview.audio_needs_transcode(acodec))
    place = preview.CapturePlace(segment_number=span.segment_number, base=span.base,
                                 span_end=None if span.growing else span.end,
                                 follow_state=state if span.growing else None, live=at_live)
    try:
        path = playback.resolve_segment_file(rec, span.file_path, cfg)
        session = preview.start_file_playback(rec.id, rec.name, path, at, transcode_audio=transcode,
                                              capture=place, interlaced=seg.probe_interlaced, owner=owner)
    except playback.PlaybackRefused as exc:
        raise Refused(exc.message, exc.status, owners=True)
    except preview.PreviewRefused as exc:
        # A refused place among the recording's readers is the give-way rule's own sentence,
        # which names nothing of the owner's; a launch failure can name a folder.
        raise Refused(exc.message, exc.status, owners=exc.status != 409)
    return {'recording': rec.id, 'duration': round(captured, 1), 'opened_seconds': 0,
            'capturing': state is not None, 'following': session.following,
            'span_end': round(span.end, 1) if not span.growing else None,
            'video': o.video_codec, 'audio': acodec or None, **_session_view(session, rec.id)}


#: How long after a press the file route answers for that recording on that TV, and the most
#: such presses kept: a player seeks in a film for hours, and a TV has one on screen at a time.
FILE_GRANT_SECONDS = 12 * 3600
FILE_GRANTS_MAX = 500
_grants_lock = threading.Lock()
_file_grants: dict = {}     # (device id, recording id) -> monotonic of the press


def _grant_file(device_id: int, recording_id: int) -> None:
    import time
    with _grants_lock:
        _file_grants.pop((device_id, recording_id), None)
        _file_grants[(device_id, recording_id)] = time.monotonic()
        while len(_file_grants) > FILE_GRANTS_MAX:
            _file_grants.pop(next(iter(_file_grants)))


def file_granted(device_id: int, recording_id: int) -> bool:
    """Whether this TV's viewer pressed OK on that recording and was handed its file
    (play()): the file route opens nothing for a TV that only knows an id, so a finished
    recording's storage is woken by a press and by nothing else."""
    import time
    with _grants_lock:
        at = _file_grants.get((device_id, recording_id))
    return at is not None and time.monotonic() - at <= FILE_GRANT_SECONDS


def session_of(device, recording_id: int, session_id: str):
    """This TV's own pipeline session `session_id` of that recording, or None: a TV reads and
    stops only its own."""
    if not device.login.can_watch_recordings:
        return None
    session = preview.get_session(session_id)
    if session is None or session.owner != preview.tv_owner(device.id) or session.recording_id != recording_id:
        return None
    return session


def session_state(session) -> dict:
    """A pipeline session as its TV is told about it: whether it is still going and, when it is
    not, why, in the preview's own words."""
    view = {'session': session.id, 'state': session.state.lower(), 'source_done': session.source_done,
            'following': session.following}
    if not session.live:
        view['reason'] = session.reason
        view['text'] = session.reason_text()
    return view


def watching() -> list:
    """The TVs watching a recording through the pipeline now, for Watching now: each holds no
    provider connection. [{'device_id', 'recording_id', 'recording', 'following'}]."""
    out = []
    for session in preview.all_sessions():
        if session.live and session.owner.startswith('tv:') and session.recording_id is not None:
            out.append({'device_id': int(session.owner[3:]), 'recording_id': session.recording_id,
                        'recording': session.recording_name, 'following': session.following})
    return out


def device_gone(device_id: int) -> None:
    """A TV was removed: its recording play ends, and what was kept for it is dropped."""
    preview.stop_owner(preview.tv_owner(device_id), preview.REASON_USER, forget=True)
    with _grants_lock:
        for key in [k for k in _file_grants if k[0] == device_id]:
            del _file_grants[key]


def every_device_gone() -> None:
    """No TV may play right now (the player API was turned off, or taken off the public
    port): every TV's recording play ends. The TVs stay paired."""
    for owner in {s.owner for s in preview.all_sessions() if s.live and s.owner.startswith('tv:')}:
        preview.stop_owner(owner, preview.REASON_USER)
    with _grants_lock:
        _file_grants.clear()


def own_recording_for(login, feed_id: Optional[int], cfg) -> Optional[dict]:
    """What a refused tune-in tells a TV about the recording its own login is making, so it can
    offer "Back to the recording": {'id', 'title', 'same_channel'}, or None when the login
    makes none or may not watch recordings. `same_channel` says the recording is of the very
    channel that was asked for."""
    if not login.can_watch_recordings:
        return None
    own = output_feed.login_recordings(login.feed_login_id)
    if not own:
        return None
    row = _row_of(cfg, login, feed_id) if feed_id is not None else None
    same = None
    if row is not None:
        group_id = _group_id_of(row)
        same = next((r for r in own
                     if (group_id is not None and r.group_id == group_id)
                     or (group_id is None and r.group_id is None and row.listings_provider_channel_id is not None
                         and r.provider_channel_id == row.listings_provider_channel_id)), None)
    rec = same or own[0]
    return {'id': rec.id, 'title': rec.title, 'same_channel': same is not None}
