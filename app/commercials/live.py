"""Commercials on live channels: which streams are checked, what is kept of what was found, and
what a TV on one is told of it (dev/docs/DESIGN-commercials.md 4.5, 4.6, dev/changelog/2476, 2490).

A LiveCheck is one source of one shared connection's (output_feed._FanRing holds it, as it holds
the minutes kept for rewind): the connection hands it every chunk it hands its plays, and it
passes them to the detector's process and writes down each answer and when it came.

- **The connection never waits for it.** append() notes the chunk and returns. A check that falls
  behind or whose process stops ends with a sentence, and the channel plays on.
- **should_check() is the one answer to "is this stream checked".** Everything it goes by is in
  the Asked it is given, so a rule by login, TV, kind of show or recording is a line there.
- **A new source is a new check.** The connection ends the old one at the change, and the keeper
  starts the next with nothing carried over.
- **It says when, and never what to do about it.** told() is the answers by the stream's own
  timestamps; where that is on a TV's screen is output_feed.commercials_view()'s, and the icon,
  the mute and the pause are the TV app's own.
- The keeper is one thread, and the only writer of `commercial_checks`. It runs while a
  ChannelBin TV is on a channel and the switch is on, or while something is not written yet.
"""
import itertools
import json
import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import NamedTuple, Optional

from ..fmt_utils import counted, iso_or_none
from ..proc_utils import ts_jump_seconds
from . import image_model, service

log = logging.getLogger(__name__)

KEEP_DAYS = 30
TURN_SECONDS = 1.0
#: How often a running check is written, so a crash loses no more than this of it.
SAVE_SECONDS = 60.0
#: How long a channel with no sport on waits to be asked again, and a running check to have its
#: program looked up again.
ASK_AGAIN_SECONDS = 60.0
#: How long after a failed download of the image model the next try waits.
DOWNLOAD_AGAIN_SECONDS = 3600.0
PRUNE_SECONDS = 3600.0
#: The spacing of `clock`'s rows, in seconds of the stream.
CLOCK_SECONDS = 10.0
#: A jump in the stream's timestamps past this is closed by the detector's ffmpeg
#: (proc_utils.build_ad_check_cmds(), -dts_delta_threshold), so its seconds do not count it.
JUMP_SECONDS = 1.0
#: What the TVs say is kept to this many rows: a day of one TV's.
PICTURES_KEPT = 8640

#: How long a check has to have run before "show" means much: the detector goes by how this channel
#: has looked and sounded so far.
LEARNING_SECONDS = 180
#: "Not sure" is the detector's own sureness, averaged over the last UNSURE_OVER answers, under
#: UNSURE_BELOW percent. On the US sports recordings that is 2% of the time, and a third of what it is up
#: on is wrong (dev/changelog/2499). Nothing is muted or left alone because of it: muting only when sure
#: missed 75 more seconds of commercials in one game to save 18 of the show (dev/changelog/2490).
UNSURE_OVER, UNSURE_BELOW = 5, 60
#: How long a program still counts as a sport after the guide last said one was on: a game runs
#: past its listing, and a TV that mutes sports only keeps muting it.
SPORT_LASTS_SECONDS = 45 * 60.0
#: What the viewers did about a check is kept to this many rows.
PRESSES_KEPT = 2000

#: The most a check is given at once as it starts.
START_MAX_BYTES = service.PENDING_MAX_BYTES // 2

ENDED_SOURCE = 'The channel\'s stream changed.'
ENDED_LEFT = 'No ChannelBin TV was on the channel any more.'
ENDED_CHANNEL = 'The channel stopped.'
ENDED_OFF = 'Looking for commercials was switched off.'
ENDED_RESTART = 'ChannelBin stopped.'

NOT_ON = 'Looking for commercials is switched off.'
NOT_HERE = 'ChannelBin is not looking for commercials on this channel.'

#: One letter for each second in `answers`.
LETTERS = {service.SHOW: 's', service.AD: 'a', service.AD_BESIDE_SHOW: 'b'}
STATES = {letter: state for state, letter in LETTERS.items()}
PICTURE_KEYS = ('t', 'device_id', 'picture', 'answered', 'buffered', 'paused')
PRESS_KEYS = ('t', 'device_id', 'did', 'second')
LOAD_KEYS = ('t', 'cpu_seconds', 'memory_mb', 'checks')

WHY_SPORTS_CHANNEL = 'a sports channel\'s game'
WHY_GAME = 'a game'
WHY_CATEGORY = 'the guide says sports'
WHY_EVERYTHING = 'a TV set to mute everything'
#: Some guides give no category and end the description with it instead: "... (sports) - 2026-12-30".
#: Alone it is a game; the shows about games there say "Sports talk" or the sport's name.
SPORTS_AT_THE_END = re.compile(r'\(sports\)(?: - \d{4}-\d\d-\d\d)?\s*$', re.IGNORECASE)


class Showing(NamedTuple):
    """What a channel has on: `why` it counts as a sport ('' when it does not)."""
    why: str = ''
    title: str = ''
    start: Optional[datetime] = None
    stop: Optional[datetime] = None
    event_id: Optional[int] = None


class Asked(NamedTuple):
    """Everything should_check() goes by."""
    switched_on: bool
    tv_watching: bool
    showing: Showing
    recording_id: Optional[int] = None
    everything: bool = False        # a TV on it is set to mute every kind of show


def should_check(asked: Asked) -> bool:
    """Whether this stream is checked: a ChannelBin TV is watching it, and a sport is on or that TV
    wants every kind of show. Asked once a minute until it is yes, and never again for that source,
    so a game that runs past its listing is checked to its end."""
    return asked.switched_on and asked.tv_watching and (bool(asked.showing.why) or asked.everything)


class Told(NamedTuple):
    """What a check has answered, by the stream's timestamps."""
    seconds: int                    # how many it has answered
    answered: float                 # how far that is
    learned: float                  # where its first LEARNING_SECONDS end
    spans: list                     # [(from, to, state, whether it is not sure)], oldest first


_serials = itertools.count(1)


class LiveCheck:
    """One source of one connection being checked, and what is known of it so far. begin() and
    append() are the connection's, under its ring's lock; the rest any thread's."""

    def __init__(self, cfg: dict, source, showing: Showing):
        self.channel_id, self.channel_name = source.channel_id, source.channel_name
        self.account_id, self.recording_id = source.account_id, source.recording_id
        self.why = showing.why or WHY_EVERYTHING
        self.serial = next(_serials)                # tells it from every other one, gone ones included
        self.programs = []
        self._sport_until = float('-inf')
        self.row_id: Optional[int] = None
        self.started_at, self.started_mono = datetime.utcnow(), time.monotonic()
        self.ended_at: Optional[datetime] = None
        self.ended_why = ''
        self.saved_mono = self.looked_mono = self.started_mono
        self._cfg = cfg
        self._lock = threading.Lock()
        self._detector: Optional[service.AdCheck] = None
        self._starts_at: Optional[float] = None     # the stream's timestamp its second 0 begins at
        self._reached = -1.0                        # the detector's seconds that have come
        self._newest_at: Optional[float] = None
        self._jumps = []                            # (the timestamp after it, seconds it skipped)
        self._arrived: deque = deque()              # (seconds of the stream, when they had come)
        self._said, self._sure, self._took = [], [], []
        self._spans = []                            # [first second, the one after its last, letter, not sure]
        self._clock, self._pictures, self._load, self._presses = [], [], [], []
        self._keyframe: Optional[float] = None
        self._gaps = []
        self.note_showing(showing)

    @property
    def over(self) -> bool:
        return self.ended_at is not None

    # ── The connection's side: never waits ──

    def begin(self, starts_at: Optional[float]) -> None:
        self._starts_at = starts_at
        self._detector = service.open_live(self._cfg, f'"{self.channel_name}"', self._answer, self._over, self._picture)

    def append(self, data: bytes, now: float, at: Optional[float]) -> None:
        """`data` arrived at `now` (monotonic) and brought the stream to its timestamp `at`."""
        if self.over:
            return
        if at is not None:
            with self._lock:
                if self._starts_at is None:
                    self._starts_at = at
                before = self._starts_at if self._newest_at is None else self._newest_at
                # Its own timestamps are read only when it moved the stream on by more than that.
                skipped = ts_jump_seconds(data, before, at, JUMP_SECONDS) if at - before > JUMP_SECONDS else 0.0
                if skipped:
                    self._jumps.append((at, skipped))
                self._newest_at = at
                reached = self._second_of(at)
                if reached >= self._reached + 0.1:
                    self._arrived.append((reached, now))
                    if not self._clock or reached >= self._clock[-1][0] + CLOCK_SECONDS:
                        self._clock.append((round(reached, 1), round(now - self.started_mono, 1)))
                    self._reached = reached
        self._detector.feed(data)

    def _second_of(self, at: float) -> float:
        """Which of the detector's seconds the stream's timestamp `at` is in: counted from where the
        check began, less the jumps before it. Inside a jump, where the jump is."""
        second = at - self._starts_at
        for after, length in self._jumps:
            second -= max(0.0, min(length, at - (after - length)))
        return second

    def _at_of(self, second: float) -> float:
        """The stream's timestamp the detector's `second` begins at: _second_of() the other way."""
        at = self._starts_at + second
        for after, length in self._jumps:
            if at >= after - length:
                at += length
        return at

    def close(self, why: str) -> None:
        self._end(why)
        if self._detector is not None:
            self._detector.close()

    # ── What the detector and the TVs say ──

    def _answer(self, second: int, state: str, share: list) -> None:
        now = time.monotonic()
        with self._lock:
            # A second has come once the stream has reached its end.
            while self._arrived and self._arrived[0][0] < second + 1:
                self._arrived.popleft()
            came = self._arrived[0][1] if self._arrived else None
            self._said.append(LETTERS[state])
            self._sure.append(round(100 * share[list(LETTERS).index(state)]))
            self._took.append(None if came is None else round(now - came, 1))
            late = self._sure[-UNSURE_OVER:]
            is_now = [LETTERS[state], sum(late) < UNSURE_BELOW * len(late)]
            if self._spans and self._spans[-1][2:] == is_now:
                self._spans[-1][1] += 1
            else:
                self._spans.append([len(self._said) - 1, len(self._said), *is_now])

    def _picture(self, when: float) -> None:
        with self._lock:
            if self._keyframe is not None and when > self._keyframe:
                self._gaps.append(round(when - self._keyframe, 2))
            self._keyframe = when

    def _over(self, why: Optional[str]) -> None:
        self._end(why or ENDED_CHANNEL)

    def _end(self, why: str) -> None:
        with self._lock:
            if self.ended_at is None:
                self.ended_why, self.ended_at = why, datetime.utcnow()

    def note_picture(self, device_id: Optional[int], at: Optional[float], buffered: Optional[float],
                     paused: bool, now: float) -> None:
        """A TV said the picture on it is the stream's timestamp `at`. Kept beside how far the
        answers had come at that moment, which is the whole question: were they there first."""
        with self._lock:
            if self.ended_at is not None or at is None or self._starts_at is None or len(self._pictures) >= PICTURES_KEPT:
                return
            self._pictures.append((round(now - self.started_mono, 1), device_id, round(self._second_of(at), 1),
                                   len(self._said), buffered, int(bool(paused))))

    def told(self, since: int = 0) -> Optional[Told]:
        """What it has answered. With `since`, the `seconds` of an earlier one, only the spans that are
        new or have grown from there on: an answer is never taken back. None while nothing with a
        timestamp has come."""
        with self._lock:
            if self._starts_at is None:
                return None
            spans = []
            for first, after, letter, unsure in reversed(self._spans):
                if after < since:
                    break
                spans.append((self._at_of(first), self._at_of(after), STATES[letter], unsure))
            return Told(len(self._said), self._at_of(len(self._said)), self._at_of(LEARNING_SECONDS), spans[::-1])

    @property
    def sport(self) -> bool:
        return time.monotonic() < self._sport_until

    def note_press(self, device_id: Optional[int], did: str, at: Optional[float]) -> None:
        """Somebody at a TV turned the sound back on over what was called a commercial (`did`), with the
        picture at the stream's timestamp `at`; or the TV paused to let the answers get ahead."""
        with self._lock:
            if len(self._presses) < PRESSES_KEPT:
                second = None if at is None or self._starts_at is None else round(self._second_of(at), 1)
                self._presses.append((round(time.monotonic() - self.started_mono, 1), device_id, did, second))

    # ── The keeper's side ──

    def note_showing(self, showing: Showing) -> None:
        """Keep the program when it is not the one kept last, with the stream's second it was
        first seen at."""
        if showing.why:
            self._sport_until = time.monotonic() + SPORT_LASTS_SECONDS
        known = [showing.title, iso_or_none(showing.start), iso_or_none(showing.stop), showing.event_id]
        if (showing.title or showing.event_id) and (not self.programs or self.programs[-1][1:] != known):
            self.programs.append([max(0, round(self._reached)), *known])

    def note_load(self, cpu: float, memory: int, checks: int) -> None:
        with self._lock:
            self._load.append((round(time.monotonic() - self.started_mono, 1), round(cpu, 1),
                               round(memory / 1e6), checks))

    def row(self) -> dict:
        """What commercial_checks holds of it."""
        # Copied under the lock and worked on outside it: the relay's append() takes it too.
        with self._lock:
            said, sure, took, gaps = ''.join(self._said), list(self._sure), list(self._took), list(self._gaps)
            clock, pictures, load = list(self._clock), list(self._pictures), list(self._load)
            presses = list(self._presses)
            jumps = [(round(self._second_of(at), 1), round(length, 1)) for at, length in self._jumps]
            ended_at, ended_why = self.ended_at, self.ended_why or None
        gaps.sort()
        return {
            'channel_id': self.channel_id, 'channel_name': self.channel_name, 'account_id': self.account_id,
            'recording_id': self.recording_id, 'why': self.why,
            'started_at': self.started_at, 'ended_at': ended_at, 'ended_why': ended_why,
            'detector': self._detector.version if self._detector is not None else None,
            'seconds': len(said), 'ad_seconds': len(said) - said.count('s'),
            'keyframe_seconds': gaps[len(gaps) // 2] if gaps else None,
            'keyframe_longest': gaps[-1] if gaps else None,
            'programs': _packed(self.programs),
            'answers': _packed({'is': said, 'sure': sure, 'took': took}),
            'measures': _packed({
                'clock': clock, 'jumps': jumps,
                'pictures': {'keys': PICTURE_KEYS, 'rows': pictures},
                'presses': {'keys': PRESS_KEYS, 'rows': presses},
                'load': {'keys': LOAD_KEYS, 'rows': load}})}


def _packed(what) -> str:
    return json.dumps(what, separators=(',', ':'))


# ── What a channel has on ────────────────────────────────────────────────────────────────────

def showing_on(channel_id: int, event_id: Optional[int], now: datetime) -> Showing:
    """What channel `channel_id` has on now. `event_id` is the game a ChannelBin sports channel is
    playing on it."""
    from .. import db
    from ..database import Channel, EPGEntry, SPORTS_MATCH_KIND_GUIDE, SportsEvent
    from ..sports_data import event_game_name
    from ..sports_feed import event_window
    from ..sports_match import strong_on_streams
    stream = db.session.query(Channel.provider_channel_id).filter(Channel.id == channel_id).scalar()
    title = category = description = ''
    start = stop = None
    if stream is not None:
        listed = (db.session.query(EPGEntry.title, EPGEntry.category, EPGEntry.start_time, EPGEntry.stop_time,
                                   EPGEntry.description)
                  .filter(EPGEntry.provider_channel_id == stream, EPGEntry.start_time <= now, EPGEntry.stop_time > now)
                  .order_by(EPGEntry.start_time.desc()).first())
        if listed is not None:
            title, category, start, stop = listed[0] or '', listed[1] or '', listed[2], listed[3]
            description = listed[4] or ''
    why = WHY_SPORTS_CHANNEL if event_id is not None else ''
    if event_id is None and stream is not None:
        for _stream, kind, _airing, listed_at, event, _league in strong_on_streams([stream], now):
            window = event_window(event)
            on = (listed_at == start if kind == SPORTS_MATCH_KIND_GUIDE
                  else window is not None and window[0] <= now < window[1])
            if on and (kind != SPORTS_MATCH_KIND_GUIDE or start is not None):
                why, event_id = WHY_GAME, event.id
                break
    if not why and ('sport' in category.lower() or SPORTS_AT_THE_END.search(description)):
        why = WHY_CATEGORY
    if not title and event_id is not None:
        event = db.session.get(SportsEvent, event_id)
        title = event_game_name(event) if event is not None else ''
    return Showing(why, title, start, stop, event_id)


# ── The switch ───────────────────────────────────────────────────────────────────────────────

_lock = threading.Lock()        # the five below; nothing else is taken under it
_on = False
_mute = False                   # whether the TVs may mute what is found
_keeper: Optional[threading.Thread] = None
_problem = ''                   # why nothing can be checked, in a sentence, for the settings page
_running = 0
_turning = threading.Lock()     # one turn at a time: the keeper's own state below
_checks: list = []              # every LiveCheck not yet written for the last time
_asked: dict = {}               # _key() -> when to ask about that source again
_download_after = _pruned_mono = float('-inf')


def switched_on() -> bool:
    return _on


def may_mute() -> bool:
    return _on and _mute


def refresh(cfg: Optional[dict] = None) -> None:
    """The switch may have changed: at the start, and at every save. Off ends every check."""
    global _on, _mute, _problem
    if cfg is None:
        from ..config import load_config
        cfg = load_config()
    settings = cfg.get('integrations', {}).get('output_feed', {})
    on = settings.get('find_commercials') is True
    with _lock:
        _on, _mute, _problem = on, settings.get('mute_commercials') is True, ''
    if not on:
        from .. import output_feed
        for source in output_feed.tv_sources():
            source.fan.end_check(ENDED_OFF)


def switch_on_problem(on_progress=None) -> Optional[str]:
    """Get ready to be switched on, which may download the image model. None when it can be, else
    why not, as a sentence."""
    problem = service.problem()
    if problem == image_model.NOT_HERE:
        problem = image_model.download(on_progress)
    return problem


def settle_at_start() -> None:
    """A check still open in the table was running when ChannelBin stopped. And what is past its days
    goes, which nothing else does while the switch is off."""
    from .. import db
    from ..database import CommercialCheck
    from ..db_utils import retry_on_locked

    @retry_on_locked()
    def _close():
        CommercialCheck.query.filter(CommercialCheck.ended_at.is_(None)).update(
            {'ended_at': CommercialCheck.saved_at, 'ended_why': ENDED_RESTART}, synchronize_session=False)
        db.session.commit()
    _close()
    _prune(time.monotonic())


# ── The keeper ───────────────────────────────────────────────────────────────────────────────

def ensure_keeper(app) -> None:
    """Called twice a second by the relay while a ChannelBin TV is watching, so a keeper that has
    just decided to end is replaced at the next call."""
    global _keeper
    with _lock:
        if _keeper is None or not _keeper.is_alive():
            _keeper = threading.Thread(target=_keep, args=(app,), name='commercials-keeper', daemon=True)
            _keeper.start()


def _keep(app) -> None:
    from .. import db
    while True:
        with app.app_context():
            try:
                busy = turn()
            except Exception:               # noqa: BLE001 - one turn's failure must not end the watching
                log.exception('Commercials: a turn of the keeper failed')
                db.session.rollback()
                busy = True
        if not busy:
            return
        time.sleep(TURN_SECONDS)


def turn() -> bool:
    """Start what is owed a check, write what is due. Whether there is anything left to look after."""
    global _running
    from .. import output_feed
    with _turning:
        now = time.monotonic()
        sources = output_feed.tv_sources() if _on else []
        for source in sources:
            _look_at(source, now)
        keys = {_key(source) for source in sources}
        for key in [k for k in _asked if k not in keys]:
            del _asked[key]
        running = sum(not c.over for c in _checks)
        for check in list(_checks):
            over = check.over
            if over or now - check.saved_mono >= SAVE_SECONDS:
                use = service.process_use()
                if use is not None and not over:
                    check.note_load(*use, running)
                _save(check)
                check.saved_mono = now
                if over:
                    _checks.remove(check)
                    log.info('Commercials, "%s": %s checked, %s of it commercials. %s', check.channel_name,
                             counted(len(check._said), 'second'), counted(check.row()['ad_seconds'], 'second'),
                             check.ended_why)
        _running = running
        _prune(now)
        return bool(sources or _checks)


def _key(source) -> tuple:
    # A TV that wants everything is asked for at once, not when the last answer's minute is up.
    return id(source.fan), source.source, source.everything


def _look_at(source, now: float) -> None:
    if source.check is not None:
        check = source.check
        if not check.over and now - check.looked_mono >= ASK_AGAIN_SECONDS:
            check.looked_mono = now
            check.note_showing(showing_on(source.channel_id, source.event_id, datetime.utcnow()))
        return
    if now < _asked.get(_key(source), now):
        return
    _asked[_key(source)] = now + ASK_AGAIN_SECONDS
    showing = showing_on(source.channel_id, source.event_id, datetime.utcnow())
    if not should_check(Asked(_on, True, showing, source.recording_id, source.everything)) or not _ready(now):
        return
    from ..config import load_config
    check = LiveCheck(load_config(), source, showing)
    if source.fan.start_check(check, source.source):
        _checks.append(check)
        log.info('Commercials: checking "%s" (%s)', check.channel_name, check.why)
        # The switch may have gone off since this turn read it: off ends only what it can see.
        if not _on:
            source.fan.end_check(ENDED_OFF)


def _ready(now: float) -> bool:
    """Whether the detector can run. A model that is gone (a restored backup turned the switch on,
    a new /config) is downloaded here."""
    global _problem, _download_after
    problem = service.problem()
    if problem == image_model.NOT_HERE and now >= _download_after:
        problem = image_model.download()
        _download_after = now + DOWNLOAD_AGAIN_SECONDS if problem else float('-inf')
    if problem and problem != _problem:
        log.warning('Commercials: nothing can be checked. %s', problem)
    _problem = problem or ''
    return not problem


def _save(check: LiveCheck) -> None:
    from .. import db
    from ..database import CommercialCheck
    from ..db_utils import retry_on_locked
    values = {**check.row(), 'saved_at': datetime.utcnow()}

    @retry_on_locked()
    def _write():
        row = db.session.get(CommercialCheck, check.row_id) if check.row_id is not None else None
        if row is None:
            row = CommercialCheck(**values)
            db.session.add(row)
        else:
            # The channel's link is cleared when it is deleted (detach_channel_references): never put back.
            for key, value in values.items():
                if key != 'channel_id':
                    setattr(row, key, value)
        db.session.commit()
        return row.id
    check.row_id = _write()


def _prune(now: float) -> None:
    global _pruned_mono
    if now - _pruned_mono < PRUNE_SECONDS:
        return
    _pruned_mono = now
    from .. import db
    from ..database import CommercialCheck
    from ..db_utils import retry_on_locked

    @retry_on_locked()
    def _drop():
        gone = CommercialCheck.query.filter(
            CommercialCheck.started_at < datetime.utcnow() - timedelta(days=KEEP_DAYS)).delete(synchronize_session=False)
        db.session.commit()
        return gone
    if _drop():
        log.info('Commercials: checks older than %d days removed', KEEP_DAYS)


def status_words() -> str:
    """What it is doing and what it has kept, for the switch's own row on the settings pages."""
    from .. import db
    from ..database import CommercialCheck
    kept, seconds = db.session.query(db.func.count(CommercialCheck.id), db.func.sum(CommercialCheck.seconds)).one()
    said = []
    if _on:
        said.append(f'It cannot check anything: {_problem}' if _problem
                    else f'Checking {counted(_running, "channel")} now.' if _running else 'Checking nothing right now.')
    if kept:
        said.append(f'{counted(kept, "check")} kept, {(seconds or 0) / 3600:.1f} hours in all.')
    return ' '.join(said)


def reset_for_tests() -> None:
    global _on, _mute, _keeper, _problem, _running, _download_after, _pruned_mono
    _on, _mute, _problem, _running = False, False, '', 0
    _checks.clear()
    _asked.clear()
    _download_after = _pruned_mono = float('-inf')
    _keeper = None
