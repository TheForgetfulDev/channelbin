"""The channels like one a person said is wrong for a game, put after that game's other channels.

A mark ("Problem with this channel?" on a play, live or finished, on the website or a TV, and
Remove on a game's listings) is about one provider stream, and the next channel down a game's list
is often the same broadcaster under another name: TSN 1 and TSN 1 RAW, Altitude Alternate and
Altitude, NBC Sports California and its (A) feed. With the mark made for a game and the
`channel_choice.skip_like_marked` setting on, the channels like the marked one go where a channel
set to be tried last goes (seat_moves.PLACE_LAST), **for that game only**: after every other channel
of it, and still used when nothing else is left. The dialog has a switch for one mark, and a TV
follows the setting. Turned off, marks already kept are not read, so every channel is back in its
usual place at once.

What is alike (keys()): the same channel once quality and feed marks are off its name, or the same
guide id, the two compared as one spelling, since a provider's guide id is often the channel's name.
A local station is alike only by its call sign, so leaving one ABC leaves every other ABC where it
is. An event channel is named for its game, so its name says nothing here. The marked stream itself,
on whichever account, is not "like" it: which of its copies the mark covers is the mark's own answer
(channel_avoids.REACH_*).

A mark kept for a game is a GameChannelMark row, holding the marked channel's keys as they were, so
nothing here depends on a channel row that can be renamed or deleted. It goes with its game, and
with the answer it was made beside when that is undone. "Just this play" keeps nothing in the
database: its mark is on the play (RelaySession.like_marks).
"""
import json
import re
import unicodedata

from . import db
from .database import Channel, GameChannelMark, SportsEvent
from .db_utils import chunked

SETTING = 'channel_choice.skip_like_marked'

#: What a provider adds to a channel's name for a quality, a backup or a second feed of it.
_MARKS = frozenset((
    'hd', 'fhd', 'uhd', 'sd', 'hq', 'lq', 'low', '4k', '8k', '3840p', '2160p', '1080p', '1080i', '720p', '576p',
    'hdr', 'hevc', 'h264', 'h265', 'x265', '25fps', '30fps', '50fps', '60fps', 'fps', 'raw', 'vip', 'backup', 'bk',
    'alternate', 'alt', 'feed'))
#: A curated playlist's id for one game, on every channel showing it (sports_match._load_shared_ids()).
_GAME_ID = re.compile(r'teamarr-event-', re.IGNORECASE)
#: "US: ", "|US| ", "NOW| ", "UK-NOWTV| ", "CA EN: ": who sells it, before the channel's own name.
_PREFIX = re.compile(r'^\s*\|?\s*[A-Za-z0-9][A-Za-z0-9 \-]{0,8}\s*[:|]\s*')
#: "(A)", "(D11)", "[F]": which of a provider's feeds of it this is.
_FEED = re.compile(r'[(\[]\s*(?:[A-Za-z]\d{0,2}|BK\s*\d?)\s*[)\]]')
_BRACKETS = re.compile(r'[()\[\]]')
#: A US or Canadian station's call sign, in the brackets most names give it or on its own.
_CALL_IN_BRACKETS = re.compile(r'\(\s*([KWC][A-Z]{2,3})(?:-[A-Z0-9]+)?\s*\)')
_CALL_ALONE = re.compile(r'\b([KW][A-Z]{3})\b')
_NOT_A_CALL = frozenset(('WEST', 'KIDS', 'WILD', 'WITH', 'KICK', 'WORD', 'WAVE'))
_NETWORK = re.compile(r'\b(abc|cbs|nbc|fox|cw|pbs|mnt|mynetworktv|ion|telemundo|univision|unimas|ctv|cbc|global|citytv)\b')
#: A network's own cable channel, which is no local station.
_CABLE = re.compile(r'\b(sports?|news|business|deportes|network|gold|drama|comedy|sci|life|universo|soul)\b')
_COUNTRY_END = re.compile(r'\.[a-z]{2,3}$')


def enabled(cfg=None) -> bool:
    """Whether a mark puts the channels like it back too."""
    if cfg is None:
        from .config import load_config
        cfg = load_config()
    return (cfg.get('channel_choice') or {}).get('skip_like_marked', True) is True


def _key(text: str) -> str:
    """One channel's name or guide id as a key: '' when nothing in it says which channel."""
    text = unicodedata.normalize('NFKC', text or '')
    network = _NETWORK.search(text.lower())
    if network is not None and not _CABLE.search(text.lower()):
        call = _CALL_IN_BRACKETS.search(text) or next(
            (m for m in _CALL_ALONE.finditer(text) if m.group(1) not in _NOT_A_CALL), None)
        return f'station {call.group(1)}' if call is not None else ''
    text = _FEED.sub(' ', text)
    while (cut := _PREFIX.sub('', text, count=1)) != text and cut.strip():
        text = cut
    words = re.findall(r'[a-z0-9]+', _BRACKETS.sub(' ', text.lower().replace('+', ' plus ')))
    # "Sky Sport Plus" and "Sky Sports+" are one channel.
    key = ''.join(w for w in words if w not in _MARKS).replace('sports', 'sport')
    # A bare number, or a letter or two, names no channel.
    return key if len(key) > 2 and any(c.isalpha() for c in key) else ''


def keys(name: str, guide_id: str = '', category: str = '') -> frozenset:
    """What says which channel this is; two channels sharing one are alike. Pure."""
    from .event_channels import is_event_category
    out = set()
    if not is_event_category(category):
        out.add(_key(name))
    guide_id = (guide_id or '').strip()
    # A provider's filler id ("CheckFixtures.dummy") is on channels that share nothing else, and a
    # playlist's game id says which game it is, not which channel.
    if 'dummy' not in guide_id.lower() and not _GAME_ID.match(guide_id):
        out.add(_key(_COUNTRY_END.sub('', guide_id)))
    return frozenset(out - {''})


def _rows(channel_ids) -> list:
    out = []
    for chunk in chunked(sorted({i for i in channel_ids if i is not None}), 900):
        out += db.session.query(Channel.id, Channel.name, Channel.epg_channel_id, Channel.category_name,
                                Channel.provider_channel_id).filter(Channel.id.in_(chunk)).all()
    return out


def offered(event_id, channel_ids, cfg=None) -> bool:
    """Whether the dialog offers to put the channels like these back too, and a TV's answer does it:
    the setting on, a game to do it for, and a name or guide id that says which channel one is."""
    return (event_id is not None and enabled(cfg)
            and any(keys(r.name, r.epg_channel_id, r.category_name) for r in _rows(channel_ids)))


def mark(event_id: int, channel_ids, answers=()) -> int:
    """Keep that these channels were marked for the game `event_id`, beside the `answers`
    (ChannelAvoid) the same press kept, in the caller's retry_on_locked unit (no commit). One per
    stream and answer, so one undone leaves what another said. Returns how many of the
    streams are marked now, 0 when nothing in their names or guide ids says what is like them."""
    stream_of = {r.id: r.provider_channel_id for r in _rows([a.channel_id for a in answers])}
    answer_of = {stream_of.get(a.channel_id): a.id for a in answers}
    had = set(db.session.query(GameChannelMark.provider_channel_id, GameChannelMark.avoid_id)
              .filter_by(event_id=event_id).tuples())
    marked = set()
    for ch in _rows(channel_ids):
        found = keys(ch.name, ch.epg_channel_id, ch.category_name)
        if not found or ch.provider_channel_id is None:
            continue
        marked.add(ch.provider_channel_id)
        mine = (ch.provider_channel_id, answer_of.get(ch.provider_channel_id))
        if mine in had:
            continue
        had.add(mine)
        # provider-channel-write-ok: a mark on a game naming the stream, not the stream's own row
        db.session.add(GameChannelMark(event_id=event_id, provider_channel_id=ch.provider_channel_id,
                                       channel_keys=json.dumps(sorted(found)),
                                       avoid_id=mine[1]))
    return len(marked)


def unmark(channel_ids, event_id=None) -> None:
    """Take the marks on these channels' streams back: for the game `event_id`, when a person answers
    about it again with the switch off, or, with none given, the ones no answer holds, when "try it
    last" is set back. No commit."""
    streams = sorted({r.provider_channel_id for r in _rows(channel_ids)} - {None})
    for chunk in chunked(streams, 900):
        GameChannelMark.query.filter(
            GameChannelMark.provider_channel_id.in_(chunk),
            GameChannelMark.event_id == event_id if event_id is not None else GameChannelMark.avoid_id.is_(None),
        ).delete(synchronize_session=False)


def forget_answers(avoid_ids) -> None:
    """The marks made beside these answers, when they are undone or deleted. No commit."""
    for chunk in chunked(sorted(set(avoid_ids)), 900):
        GameChannelMark.query.filter(GameChannelMark.avoid_id.in_(chunk)).delete(synchronize_session=False)


def forget_events(event_ids) -> None:
    """The marks of games being pruned, whose ids the next games stored can be handed. No commit."""
    for chunk in chunked(sorted({i for i in event_ids if i is not None}), 900):
        GameChannelMark.query.filter(GameChannelMark.event_id.in_(chunk)).delete(synchronize_session=False)


def forget_league(league_id: int) -> None:
    """The marks of a deleted league's games. No commit."""
    GameChannelMark.query.filter(GameChannelMark.event_id.in_(
        db.select(SportsEvent.id).where(SportsEvent.league_id == league_id).scalar_subquery()
    )).delete(synchronize_session=False)


def like_marked(by_game: dict, cfg=None, play_marks=()) -> dict:
    """{event id: frozenset of the ids among its channels that are like one marked for it}, for
    `by_game` {event id: channel ids}. A game with none is left out. `play_marks` are channel ids
    marked for one play alone, which count for every game named here. One query while no game named
    here has a mark, a fixed few otherwise; none with the setting off."""
    by_game = {e: set(ids) for e, ids in by_game.items() if e is not None and ids}
    if not by_game or not enabled(cfg):
        return {}
    marks = {}
    for chunk in chunked(sorted(by_game), 900):
        for event_id, pc, said in db.session.query(
                GameChannelMark.event_id, GameChannelMark.provider_channel_id,
                GameChannelMark.channel_keys).filter(GameChannelMark.event_id.in_(chunk)):
            marks.setdefault(event_id, []).append((pc, frozenset(json.loads(said))))
    if play_marks:
        own = [(r.provider_channel_id, keys(r.name, r.epg_channel_id, r.category_name)) for r in _rows(play_marks)]
        for event_id in by_game:
            marks.setdefault(event_id, []).extend(own)
    if not marks:
        return {}
    rows = {r.id: r for r in _rows(set().union(*(by_game[e] for e in marks)))}
    keys_of = {i: keys(r.name, r.epg_channel_id, r.category_name) for i, r in rows.items()}
    out = {}
    for event_id, mine in marks.items():
        streams = {pc for pc, _k in mine if pc is not None}
        wanted = frozenset().union(*(k for _pc, k in mine))
        found = frozenset(i for i in by_game[event_id] if i in rows and keys_of[i] & wanted
                          and rows[i].provider_channel_id not in streams)
        if found:
            out[event_id] = found
    return out


def like_for(event_id, channel_ids, cfg=None, play_marks=(), copies=False) -> frozenset:
    """like_marked() for one game, or none. `copies` adds every other account's row of the streams
    it finds, for a pick that may take a copy."""
    found = like_marked({event_id: channel_ids}, cfg, play_marks).get(event_id, frozenset())
    if not found or not copies:
        return found
    from .test_lookup import stream_rows
    return found.union(*stream_rows(found).values())
