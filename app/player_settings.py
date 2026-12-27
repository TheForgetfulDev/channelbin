"""What each ChannelBin TV is set to show, kept here so it outlives the app on that TV and can be
changed from the website (dev/docs/DESIGN-own-player.md 5.13, dev/changelog/2380). The routes are
the TV's own in app/routes/player_api.py and the TVs card's in app/routes/iptv_output.py.

The only writer of player_devices.app_settings and app_settings_offer. ChannelBin does not know
what the settings are: the app says which it has, in its own words (the offer), and the website
draws that. So a new setting in the app needs nothing here, and one this version has never heard
of is kept and handed back as it came.

* `app_settings` is {key: value} of what differs from how the app comes. NULL is a TV that never
  said, whose own copy is then the only one: the app sends all it has. {} is a TV that said it is
  as it came, which is an answer.
* Each setting stands by itself, and the change that reaches ChannelBin last wins. A TV that was
  out of reach sends its own when it is back, so it wins over the website for what it changed.
"""
import hashlib
import json
import logging
import re
import threading
from typing import Optional

from .db_utils import retry_on_locked

log = logging.getLogger(__name__)

#: Bounds on what a TV may have stored for it, far above what the app has (24 settings).
MOST = 200
CHOICES_MOST = 50
TEXT_MAX = 300
_KEY = re.compile(r'[a-z0-9_.]{1,60}')

SWITCH, CHOICE = 'switch', 'choice'

NOT_SAID = ('This TV has not told ChannelBin its settings yet. Open ChannelBin TV on it. If this stays, '
            'its app needs an update.')
COPIED = ('This TV starts with the settings it was given, and has not connected since. Open ChannelBin TV on it, '
          'then they can be changed here.')

#: Held across a read, change and write of one TV's settings: the TV and the website may both be
#: saving, and each changes only its own keys of one stored object. ChannelBin is one process.
_write_lock = threading.Lock()


class SettingsRefused(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def _is_value(value) -> bool:
    return (isinstance(value, bool) or (isinstance(value, int) and abs(value) < 2 ** 53)
            or (isinstance(value, str) and len(value) <= TEXT_MAX))


def _same(a, b) -> bool:
    """Equal and of one kind: True is not 1."""
    return type(a) is type(b) and a == b


def clean_values(said) -> dict:
    """{key: value, or None for "as it comes"} as a TV or the website sent it. Raises SettingsRefused."""
    if not isinstance(said, dict) or len(said) > MOST:
        raise SettingsRefused(f'"values" must be an object of at most {MOST} settings.')
    for key, value in said.items():
        if not _KEY.fullmatch(key) or not (value is None or _is_value(value)):
            raise SettingsRefused('A setting is a short name with true, false, a whole number, a text or null.')
    return said


def clean_offer(said) -> list:
    """The settings a TV's app says it has, in its order. Raises SettingsRefused."""
    if not isinstance(said, list) or len(said) > MOST:
        raise SettingsRefused(f'"offers" must be a list of at most {MOST} settings.')
    out, seen = [], set()
    for one in said:
        problem = SettingsRefused('A setting offered needs "key", "label", "kind" ("switch" or "choice") and a '
                                  '"default" it can have.')
        if not isinstance(one, dict):
            raise problem
        key, kind, default = one.get('key'), one.get('kind'), one.get('default')
        texts = {name: one.get(name, '') for name in ('group', 'label', 'about')}
        if (not isinstance(key, str) or not _KEY.fullmatch(key) or key in seen or not texts['label']
                or not all(isinstance(t, str) and len(t) <= TEXT_MAX for t in texts.values())):
            raise problem
        seen.add(key)
        kept = {'key': key, **texts, 'kind': kind, 'default': default}
        if kind == SWITCH:
            if not isinstance(default, bool):
                raise problem
        elif kind == CHOICE:
            choices = one.get('choices')
            if (not isinstance(choices, list) or not 0 < len(choices) <= CHOICES_MOST
                    or not all(isinstance(c, dict) and _is_value(c.get('value')) and isinstance(c.get('label'), str)
                               and 0 < len(c['label']) <= TEXT_MAX for c in choices)
                    or not any(_same(c['value'], default) for c in choices)):
                raise problem
            kept['choices'] = [{'value': c['value'], 'label': c['label']} for c in choices]
        else:
            raise problem
        out.append(kept)
    return out


def _ready(row) -> None:
    """Raises SettingsRefused unless the website can draw this TV's settings: it needs what they are
    and the app's own list of them."""
    if row.app_settings is None:
        raise SettingsRefused(NOT_SAID, 409)
    if row.app_settings_offer is None:
        raise SettingsRefused(COPIED, 409)


def _row(device_id: int):
    from . import db
    from .database import PlayerDevice
    return db.session.get(PlayerDevice, device_id, populate_existing=True)


def _version(text: Optional[str]) -> str:
    return '' if text is None else hashlib.sha256(text.encode()).hexdigest()[:16]


def _answer(text: Optional[str]) -> dict:
    return {'version': _version(text), 'values': None if text is None else json.loads(text)}


def _stored(device_id: int) -> Optional[str]:
    from . import db
    from .database import PlayerDevice
    return db.session.query(PlayerDevice.app_settings).filter_by(id=device_id).scalar()


def version(device_id: int) -> str:
    """Moves when what is kept for this TV does; '' while nothing is."""
    return _version(_stored(device_id))


def for_tv(device_id: int) -> dict:
    """{'version', 'values'}: what ChannelBin keeps for a TV. `values` None: nothing, so its own stand."""
    return _answer(_stored(device_id))


def _merged(text: Optional[str], changes: dict) -> str:
    values = {} if text is None else json.loads(text)
    for key, value in changes.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    if len(values) > MOST:
        raise SettingsRefused(f'ChannelBin keeps at most {MOST} settings for a TV.')
    return json.dumps(values, sort_keys=True)


def save_from_tv(device_id: int, values=None, offers=None) -> Optional[dict]:
    """Keep what a TV changed (`values`) and which settings its app has (`offers`), either or
    both. Returns for_tv() as it now stands, None when the TV is gone. Writes nothing when
    nothing differs: an app says its offer at every start."""
    from . import db
    changes = None if values is None else clean_values(values)
    offer = None if offers is None else json.dumps(clean_offer(offers))

    @retry_on_locked()
    def _save_and_commit():
        row = _row(device_id)
        if row is None:
            return None
        if changes is not None:
            text = _merged(row.app_settings, changes)
            if text != row.app_settings:
                row.app_settings = text
        if offer is not None and offer != row.app_settings_offer:
            row.app_settings_offer = offer
        text = row.app_settings
        db.session.commit()
        return _answer(text)

    with _write_lock:
        return _save_and_commit()


def for_page(device_id: int) -> Optional[dict]:
    """What the website's TV settings dialog draws: {'name', 'settings': the app's offer, each with
    the `value` it has}. None when the TV is gone. Raises SettingsRefused for one that has not said."""
    row = _row(device_id)
    if row is None:
        return None
    _ready(row)
    values = json.loads(row.app_settings)
    return {'name': row.name, 'settings': [
        {**one, 'value': values[one['key']] if _fits(one, values.get(one['key'])) else one['default']}
        for one in json.loads(row.app_settings_offer)]}


def _fits(one: dict, value) -> bool:
    """Whether `value` is one the setting `one` of an offer can have."""
    if one['kind'] == SWITCH:
        return isinstance(value, bool)
    return any(_same(c['value'], value) for c in one['choices'])


def save_from_page(device_id: int, values) -> Optional[str]:
    """Keep what the owner changed for a TV on the website. Only a setting its app has, at a value
    it can have. Returns the TV's name, None when it is gone. The caller tells the TV
    (player_api.settings_changed())."""
    from . import db
    changes = clean_values(values)

    @retry_on_locked()
    def _save_and_commit():
        row = _row(device_id)
        if row is None:
            return None
        _ready(row)
        offered = {one['key']: one for one in json.loads(row.app_settings_offer)}
        kept = {}
        for key, value in changes.items():
            one = offered.get(key)
            if one is None or not _fits(one, value):
                raise SettingsRefused('The app on that TV no longer has one of these settings. Open its settings '
                                      'again.', 409)
            # As it comes is kept as nothing, as the app itself keeps it.
            kept[key] = None if _same(value, one['default']) else value
        row.app_settings = _merged(row.app_settings, kept)
        name = row.name
        db.session.commit()
        return name

    with _write_lock:
        name = _save_and_commit()
    if name is not None:
        log.info('Player API: %d settings of the TV "%s" (device %d) were changed on the website',
                 len(changes), name, device_id)
    return name


def to_copy(device_id: int, login_id: int) -> Optional[str]:
    """The stored settings a new TV on `login_id` starts with, copied from its TV `device_id`; None
    when that TV is gone, on another login, or has none. For player_api.claim()'s own write."""
    from .database import PlayerDevice
    row = PlayerDevice.query.filter_by(id=device_id, login_id=login_id).first()
    return row.app_settings if row is not None else None
