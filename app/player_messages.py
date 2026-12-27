"""Messages an owner sends to the people watching on ChannelBin TV (dev/changelog/2325,
dev/docs/DESIGN-own-player.md 5.12). The routes are the TVs card's in app/routes/iptv_output.py
and the TV's own in app/routes/player_api.py.

The only writer of player_messages and player_message_tvs. A message is sent to logins and
stored as one row per TV they had at that moment, because each TV shows it and is answered by
itself: OK on one TV clears it from no other, so everyone in the house sees it. A TV paired
later is not sent it.

A TV is told only that something changed (the event stream's `messages-changed`); what it is to
show is always unread(), so a message survives a dropped connection and a restart.

One kind is ChannelBin's own: the notice that it is about to restart (send_restart_notice(),
dev/changelog/2398). The start that follows deletes it, so it goes off every TV by itself.
"""
import logging
import re
from datetime import datetime, timedelta
from typing import Optional

from .db_utils import retry_on_locked
from .fmt_utils import counted

log = logging.getLogger(__name__)

TEXT_MAX = 500

#: How long a message is kept for a TV that has not answered it: (the label in the form, how
#: long, or None for until it is read). KEEP_NOW goes only to the TVs that are on.
KEEP_NOW = 'now'
KEEPS = {
    KEEP_NOW: ('Only show it on TVs that are on now', timedelta(hours=1)),
    'hour': ('Keep it for 1 hour', timedelta(hours=1)),
    'day': ('Keep it for 1 day', timedelta(days=1)),
    'week': ('Keep it for 1 week', timedelta(days=7)),
    'read': ('Keep it until it is read', None),
}

#: The first version of the app that shows a message.
FIRST_APP = (0, 12)
#: The first that opens what it was playing again by itself once ChannelBin is back.
COMES_BACK_APP = (0, 20)

RESTART_COMES_BACK = 'ChannelBin is about to restart. What you are watching will come back by itself.'
RESTART_STOPS = ('ChannelBin is about to restart. What you are watching will stop for a moment. '
                 'Play it again once ChannelBin is back.')
#: How long a restart notice stays up when no restart follows. An image update downloads first.
RESTART_NOTICE_LASTS = timedelta(minutes=30)


class MessageRefused(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def _app_number(version: Optional[str]) -> Optional[tuple]:
    """(0, 12) for an app that names its version '0.12.0' or '0.12.0-dev', None for one that
    names none it can be read from."""
    found = re.match(r'(\d{1,6})\.(\d{1,6})', version or '')
    return (int(found[1]), int(found[2])) if found is not None else None


def app_too_old(version: Optional[str]) -> bool:
    """Whether a TV's app is from before messages. One with no version is taken as new enough."""
    number = _app_number(version)
    return number is not None and number < FIRST_APP


def comes_back(version: Optional[str]) -> bool:
    """Whether a TV's app plays on by itself after a restart. One with no version is not
    promised to."""
    number = _app_number(version)
    return number is not None and number >= COMES_BACK_APP


def clean_text(text) -> str:
    """What was typed, as it is stored: line breaks kept, other control characters gone. Raises
    MessageRefused for nothing or too much."""
    if not isinstance(text, str):
        raise MessageRefused('Write a message first.')
    text = re.sub(r'\r\n?', '\n', text)
    text = ''.join(ch for ch in text if ch == '\n' or ch.isprintable()).strip()
    if not text:
        raise MessageRefused('Write a message first.')
    if len(text) > TEXT_MAX:
        raise MessageRefused(f'Keep the message under {TEXT_MAX} characters. This one is {len(text)}.')
    return text


def send(text, login_ids, keep, on_now) -> dict:
    """Store a message for the TVs of `login_ids`, or of every login when that is None. `on_now`
    is the ids of the TVs that are on (player_api.tvs_on_now()): with KEEP_NOW only those are
    sent it. Returns {'id', 'device_ids', 'too_old'}, the last how many of them have an app
    from before messages. Raises MessageRefused, with nothing written, when no TV
    would show it."""
    from . import db
    from .database import OutputFeedLogin, PlayerDevice, PlayerMessage, PlayerMessageTv
    text = clean_text(text)
    if not isinstance(keep, str) or keep not in KEEPS:
        raise MessageRefused('Pick how long to keep the message.')
    if login_ids is not None and not login_ids:
        raise MessageRefused('Pick at least one login to send it to.')
    lasts = KEEPS[keep][1]

    @retry_on_locked()
    def _send_and_commit():
        # A TV whose login is off is refused by the player API, so it could never fetch one.
        query = (PlayerDevice.query.join(OutputFeedLogin, OutputFeedLogin.id == PlayerDevice.login_id)
                 .filter(OutputFeedLogin.enabled.is_(True)))
        if login_ids is not None:
            query = query.filter(PlayerDevice.login_id.in_(login_ids))
        tvs = query.all()
        if not tvs:
            raise MessageRefused('No TV that can connect is paired on the logins you picked.', 409)
        if keep == KEEP_NOW:
            tvs = [tv for tv in tvs if tv.id in on_now]
            if not tvs:
                raise MessageRefused('None of those TVs is on right now, so nothing was sent. To leave it '
                                     'for them, pick how long to keep it.', 409)
            if all(app_too_old(tv.app_version) for tv in tvs):
                raise MessageRefused('The TVs that are on have an app too old to show messages, so nothing '
                                     'was sent. Update ChannelBin TV on them first.', 409)
        now = datetime.utcnow()
        row = PlayerMessage(text=text, sent_at=now, expires_at=now + lasts if lasts is not None else None)
        db.session.add(row)
        db.session.flush()
        ids = [tv.id for tv in tvs]
        db.session.add_all([PlayerMessageTv(message_id=row.id, device_id=i) for i in ids])
        db.session.commit()
        return {'id': row.id, 'device_ids': ids, 'too_old': sum(1 for tv in tvs if app_too_old(tv.app_version))}

    sent = _send_and_commit()
    log.info('Player API: message %d sent to %s', sent['id'], counted(len(sent['device_ids']), 'TV'))
    return sent


def send_restart_notice(on_now) -> list:
    """Tell the TVs that are on (`on_now`, player_api.tvs_on_now()) that ChannelBin is about to
    restart, each in the words true of its app, in place of any notice still up. Returns the ids
    of the TVs told; none is an answer, not a refusal."""
    from . import db
    from .database import OutputFeedLogin, PlayerDevice, PlayerMessage, PlayerMessageTv

    @retry_on_locked()
    def _send_and_commit():
        _delete_restart_notices()
        tvs = (PlayerDevice.query.join(OutputFeedLogin, OutputFeedLogin.id == PlayerDevice.login_id)
               .filter(OutputFeedLogin.enabled.is_(True), PlayerDevice.id.in_(list(on_now))).all())
        tvs = [tv for tv in tvs if not app_too_old(tv.app_version)]
        now = datetime.utcnow()
        for text, back in ((RESTART_COMES_BACK, True), (RESTART_STOPS, False)):
            ids = [tv.id for tv in tvs if comes_back(tv.app_version) == back]
            if not ids:
                continue
            row = PlayerMessage(text=text, sent_at=now, expires_at=now + RESTART_NOTICE_LASTS,
                                restart_notice=True)
            db.session.add(row)
            db.session.flush()
            db.session.add_all([PlayerMessageTv(message_id=row.id, device_id=i) for i in ids])
        told = [tv.id for tv in tvs]
        db.session.commit()
        return told

    told = _send_and_commit()
    if told:
        log.info('Player API: told %s that ChannelBin is about to restart', counted(len(told), 'TV'))
    return told


def _delete_restart_notices() -> list:
    """In the caller's transaction (no commit here). The ids of the TVs one was sent to."""
    from . import db
    from .database import PlayerMessage, PlayerMessageTv
    ids = [i for (i,) in db.session.query(PlayerMessage.id).filter(PlayerMessage.restart_notice.is_(True))]
    if not ids:
        return []
    sent_to = [i for (i,) in db.session.query(PlayerMessageTv.device_id)
               .filter(PlayerMessageTv.message_id.in_(ids)).distinct()]
    PlayerMessageTv.query.filter(PlayerMessageTv.message_id.in_(ids)).delete(synchronize_session=False)
    PlayerMessage.query.filter(PlayerMessage.id.in_(ids)).delete(synchronize_session=False)
    return sent_to


def clear_restart_notices() -> list:
    """Take the restart notice off every TV: ChannelBin has started, or is not restarting after
    all. Returns the ids of the TVs it was sent to."""
    from . import db

    @retry_on_locked()
    def _clear_and_commit():
        sent_to = _delete_restart_notices()
        db.session.commit()
        return sent_to

    return _clear_and_commit()


def _unread_query(device_id: int, now: datetime):
    from . import db
    from .database import PlayerMessage, PlayerMessageTv
    return (db.session.query(PlayerMessage.id, PlayerMessage.text, PlayerMessage.sent_at)
            .join(PlayerMessageTv, PlayerMessageTv.message_id == PlayerMessage.id)
            .filter(PlayerMessageTv.device_id == device_id, PlayerMessageTv.read_at.is_(None),
                    db.or_(PlayerMessage.expires_at.is_(None), PlayerMessage.expires_at > now))
            .order_by(PlayerMessage.id))


def unread(device_id: int, now: Optional[datetime] = None) -> list:
    """[(id, text, when it was sent)] a TV is to show, oldest first."""
    return [tuple(row) for row in _unread_query(device_id, now or datetime.utcnow())]


def version(device_id: int, now: Optional[datetime] = None) -> str:
    """A value that moves when what a TV is to show does: one arrived, was read, was deleted or
    ran out. '' for nothing to show."""
    return ','.join(str(row[0]) for row in unread(device_id, now))


def mark_read(device_id: int, message_id: int) -> bool:
    """Someone at the TV answered the message. False when this TV was never sent it, or it has
    been deleted. A second answer keeps the first one's time."""
    from . import db
    from .database import PlayerMessageTv

    @retry_on_locked()
    def _read_and_commit():
        row = PlayerMessageTv.query.filter_by(message_id=message_id, device_id=device_id).first()
        if row is None:
            return False
        if row.read_at is None:
            row.read_at = datetime.utcnow()
            db.session.commit()
        return True

    return _read_and_commit()


def delete(message_id: int) -> Optional[list]:
    """Delete a message, off every TV still showing it. Returns the ids of the TVs that had not
    read it, or None when it is already gone."""
    from . import db
    from .database import PlayerMessage, PlayerMessageTv

    @retry_on_locked()
    def _delete_and_commit():
        row = db.session.get(PlayerMessage, message_id)
        if row is None:
            return None
        waiting = [i for (i,) in db.session.query(PlayerMessageTv.device_id)
                   .filter_by(message_id=message_id, read_at=None)]
        PlayerMessageTv.query.filter_by(message_id=message_id).delete(synchronize_session=False)
        db.session.delete(row)
        db.session.commit()
        return waiting

    return _delete_and_commit()


def forget_devices(device_ids) -> None:
    """TVs are being removed: what they were sent goes with them, in the caller's own
    transaction (no commit here). The messages stay for the TVs that are left."""
    from .database import PlayerMessageTv
    if device_ids:
        PlayerMessageTv.query.filter(PlayerMessageTv.device_id.in_(list(device_ids))).delete(
            synchronize_session=False)


# ── What the TVs card shows ────────────────────────────────────────────────────────────────

def _when(at: datetime, now: datetime, tz, h24: bool) -> str:
    from .tz_utils import day_label, format_local
    day, clock = day_label(at, now, tz), format_local(at, 'clock', tz=tz, h24=h24)
    return clock if day == 'Today' else f'{day} {clock}'


def _tv_words(read_at, app_version, over: bool, now: datetime, tz, h24: bool) -> str:
    if read_at is not None:
        return f'read {_when(read_at, now, tz, h24)}'
    if app_too_old(app_version):
        return f'not read: its app, {app_version}, is too old to show messages'
    return 'not read before it was taken down' if over else 'not read yet'


def history(now: datetime, tz, h24: bool, limit: Optional[int] = None) -> list:
    """The messages sent, newest first, each with every TV it went to and whether it was read
    there. Two queries whatever the count."""
    from . import db
    from .database import OutputFeedLogin, PlayerDevice, PlayerMessage, PlayerMessageTv
    query = PlayerMessage.query.order_by(PlayerMessage.id.desc())
    rows = (query.limit(limit) if limit else query).all()
    if not rows:
        return []
    tvs: dict = {}
    sent_to = (db.session.query(PlayerMessageTv.message_id, PlayerMessageTv.read_at, PlayerDevice.name,
                                PlayerDevice.app_version, OutputFeedLogin.name, OutputFeedLogin.username)
               .join(PlayerDevice, PlayerDevice.id == PlayerMessageTv.device_id)
               .join(OutputFeedLogin, OutputFeedLogin.id == PlayerDevice.login_id)
               .filter(PlayerMessageTv.message_id >= rows[-1].id)
               .order_by(OutputFeedLogin.name, PlayerDevice.name, PlayerDevice.id))
    for row in sent_to:
        tvs.setdefault(row[0], []).append(row[1:])
    out = []
    for m in rows:
        over = m.expires_at is not None and m.expires_at <= now
        listed = [{'name': name, 'login': login or username, 'read': read_at is not None,
                   'state': _tv_words(read_at, app_version, over, now, tz, h24)}
                  for read_at, name, app_version, login, username in tvs.get(m.id, [])]
        read = sum(1 for tv in listed if tv['read'])
        if over:
            shown = 'No longer shown'
        elif m.expires_at is None:
            shown = 'Shown until it is read'
        else:
            shown = f'Shown until {_when(m.expires_at, now, tz, h24)}'
        out.append({
            'id': m.id, 'text': m.text, 'sent': _when(m.sent_at, now, tz, h24), 'tvs': listed,
            'summary': (f'read on {read} of {counted(len(listed), "TV")}' if listed
                        else 'the TVs it went to were removed'),
            # Said only while a TV is still to read it.
            'shown': shown if read < len(listed) else ''})
    return out
