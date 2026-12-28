"""The language a person wants to hear, and whether a channel was measured in another one.

A health check stores the language tag of the channel's audio (ChannelTest.audio_language). With a
language set (`channel_choice.language`, Settings, "Choosing channels"), every place that puts
channels in order puts one measured in another language after the ones that work and ahead of the
ones that fail their checks or that a person set to be tried last: a merged channel
(channel_groups.rank_tier()), a program's or a game's channels (seat_moves.TIER_LANGUAGE,
auto_rules._place_showings()), a play, a failover and the check before a game. It is a place in the
order and never a filter, so a channel in another language still plays when nothing else will.

It goes ahead of the health score, which is an exception to "format lock filters, health score
ranks": a healthy channel in a language the person does not follow is not the better one.

What does not count against a channel: no health check, a check that measured no language, `und`,
and a tag that is no language ChannelBin knows. Providers' tags are sometimes wrong (a US local
station tagged `spa`), which is why the channel is put later and never left out.
"""
import json

ANY = 'any'
SETTING = 'channel_choice.language'

#: (the code a choice is stored as, its name, every other spelling of it in a stream's tag). ISO
#: 639-2 gives some languages two codes (fra and fre), and some streams use the two-letter one.
_LANGUAGES = (
    ('eng', 'English', ('en',)),
    ('ara', 'Arabic', ('ar',)),
    ('bul', 'Bulgarian', ('bg',)),
    ('zho', 'Chinese', ('zh', 'chi', 'cmn', 'yue')),
    ('hrv', 'Croatian', ('hr', 'scr')),
    ('ces', 'Czech', ('cs', 'cze')),
    ('dan', 'Danish', ('da',)),
    ('nld', 'Dutch', ('nl', 'dut')),
    ('fin', 'Finnish', ('fi',)),
    ('fra', 'French', ('fr', 'fre')),
    ('deu', 'German', ('de', 'ger')),
    ('ell', 'Greek', ('el', 'gre')),
    ('heb', 'Hebrew', ('he', 'iw')),
    ('hin', 'Hindi', ('hi',)),
    ('hun', 'Hungarian', ('hu',)),
    ('ita', 'Italian', ('it',)),
    ('jpn', 'Japanese', ('ja',)),
    ('kor', 'Korean', ('ko',)),
    ('nor', 'Norwegian', ('no', 'nob', 'nno', 'nb', 'nn')),
    ('fas', 'Persian', ('fa', 'per')),
    ('pol', 'Polish', ('pl',)),
    ('por', 'Portuguese', ('pt',)),
    ('pan', 'Punjabi', ('pa',)),
    ('ron', 'Romanian', ('ro', 'rum')),
    ('rus', 'Russian', ('ru',)),
    ('srp', 'Serbian', ('sr', 'scc')),
    ('slk', 'Slovak', ('sk', 'slo')),
    ('spa', 'Spanish', ('es',)),
    ('swe', 'Swedish', ('sv',)),
    ('tur', 'Turkish', ('tr',)),
    ('ukr', 'Ukrainian', ('uk',)),
    ('urd', 'Urdu', ('ur',)),
    ('vie', 'Vietnamese', ('vi',)),
)
_NAMES = {code: name for code, name, _also in _LANGUAGES}
_CODES = {spelling: code for code, _name, also in _LANGUAGES for spelling in (code, *also)}


def options() -> list:
    """[(value, label)] for the Settings select, no preference first."""
    return [(ANY, 'Any language')] + [(code, name) for code, name, _also in _LANGUAGES]


def is_choice(value) -> bool:
    return value == ANY or value in _NAMES


def name_of(code: str) -> str:
    return _NAMES[code]


def canonical(tag) -> str:
    """The code a stream's language tag means, or '' when it names no language here (`und`,
    nothing, an unknown one). "fre" and "fra" are one; "en-US" is English."""
    head = str(tag or '').strip().lower().replace('_', '-').split('-')[0]
    return _CODES.get(''.join(c for c in head if c.isalpha()), '')


def wanted(cfg=None) -> str:
    """The code of the language to put first, or '' for no preference. A value that is no choice
    (config.yaml edited by hand) is no preference. Read once by a caller with many channels."""
    if cfg is None:
        from .config import load_config
        from .request_memo import once
        return once(SETTING, lambda: wanted(load_config()))
    return canonical((cfg.get('channel_choice') or {}).get('language'))


def in_another(test, want: str) -> bool:
    """Whether `test` (a ChannelTest or None) measured a language other than `want`, with no other
    audio track in it. Pure."""
    if not want or test is None:
        return False
    got = canonical(getattr(test, 'audio_language', None))
    if not got or got == want:
        return False
    tracks = getattr(test, 'extra_tracks', None)
    if not tracks:
        return True
    try:
        return not any(t.get('type') == 'audio' and canonical(t.get('language')) == want
                       for t in json.loads(tracks))
    except (ValueError, TypeError, AttributeError):
        return True


def other_ids(channel_ids, latest=None, cfg=None) -> frozenset:
    """The ones among `channel_ids` whose latest check measured another language than the wanted
    one. `latest` is latest_tests_by_channel() over them, read here when not handed in. Asks
    nothing of the database with no language wanted."""
    want = wanted(cfg)
    if not want:
        return frozenset()
    ids = {c for c in channel_ids if c is not None}
    if latest is None:
        from .database import ChannelTest as T
        from .test_lookup import latest_tests_by_channel
        latest = latest_tests_by_channel(ids, columns=(T.audio_language, T.extra_tracks))
    return frozenset(c for c in ids if in_another(latest.get(c), want))


def other_rows(channel_ids, latest, cfg=None) -> frozenset:
    """other_ids() with every other account's row of those streams, for a pick that may take a
    copy. Two more queries, only when there is one."""
    found = other_ids(channel_ids, latest, cfg)
    if not found:
        return found
    from .test_lookup import stream_rows
    return found.union(*stream_rows(found).values())
