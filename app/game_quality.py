"""A league's quality choice for a game's channels (DESIGN-sports-data.md 18, dev/changelog/1807).

Each league chooses the quality its games are recorded at and played at on the IPTV output, one
answer per side (app/sports_times.py keeps them): no format preference, one of a channel group's
four format strategies, or one format a person chose. It works the way a group's format lock does:
the format filters, health score ranks.

- **The format is worked out over the game's channels**, from each one's latest health check, by
  the group engine itself (channel_groups.plan_format_selection(), bitrate on the same recency
  window). A channel group's channels count toward it, since their checks measure the game's feeds
  too.
- **A channel group choosing keeps its own setting.** Where a group picks its own channel - a
  group recording, a group's showing in a play - it picks by its own format setting, which a person
  chose for it (decided at the plan gate, dev/changelog/1807), and the league's filter leaves its
  channels alone (`group_ids`). Where a walk takes a group's channels directly - the check before a
  game, a game recording's failover - the league's filter reaches them like any other, and a
  channel its group's own setting passes over (`also_passed`) is passed over too.
- **A channel never checked is never passed over** (channel_groups.filter_by_format(), shared with
  the group lock), and **zero survivors is an override**: when every channel left measured another
  format the recording or the play takes the best of them anyway and says so. A channel group in
  the list survives the filter, so it is never an override while one is left.

Read where a game's channel is chosen: a recording's failover across the game's channels
(recorder._fail_over_to_game_channel), the check before a game and its move
(channel_tester._game_check_walk, game_check.move_target), a sports channel's play and a
picture-in-picture game picture (output_feed._sports_member), and the game's channel list.
"""
from dataclasses import dataclass, field
from typing import Optional

from .fmt_utils import counted
from .sports_times import (QUALITY_FORMAT, QUALITY_HEALTHIEST, QUALITY_LABELS, SIDE_RECORD,
                           format_text)

#: The strategies that rank on bitrate, which read each channel's recent checks, not only its latest.
_BITRATE_QUALITIES = ('highest_bitrate', 'balanced')
#: How far back the formats a league's games have measured are offered under "A format you choose".
FORMATS_DAYS = 14


@dataclass(frozen=True)
class Choice:
    """One side's answer: `side` (SIDE_RECORD or SIDE_OUTPUT), the quality, and its format key under
    QUALITY_FORMAT (None when none is chosen yet)."""
    side: str
    quality: str
    fmt: Optional[tuple] = None

    @property
    def label(self) -> str:
        return QUALITY_LABELS[self.quality]

    @property
    def filters(self) -> bool:
        return self.quality != QUALITY_HEALTHIEST


def choice_for(event, side: str, cfg: dict = None, rules=None) -> Choice:
    """`side`'s answer for `event`'s league. One query; `rules` (sports_times.Rules) spares the
    config read when the caller has one."""
    from . import db
    from .database import SportsLeague
    from .sports_times import Rules
    league = db.session.get(SportsLeague, event.league_id) if event is not None else None
    rule = (rules or Rules(cfg)).of(league.tsdb_id if league is not None else None)
    return Choice(side, rule.quality(side), rule.quality_format(side))


@dataclass
class Verdict:
    """What a Choice comes to over one game's channels: the format it lands on (`key`, None when
    nothing is passed over), how many formats were measured, why that format, the single channels
    it passes over, and whether every channel left measured another format (`override`, in which
    case nothing is passed over)."""
    choice: Choice
    key: Optional[tuple] = None
    formats: int = 0
    rationale: str = ''
    passed: list = field(default_factory=list)
    override: bool = False
    measured_of: dict = field(default_factory=dict)   # channel id -> its measured format key

    def passes(self, channel_id) -> bool:
        return any(c.id == channel_id for c in self.passed)

    @property
    def passed_ids(self) -> frozenset:
        return frozenset(c.id for c in self.passed)

    def format_words(self) -> str:
        from .channel_groups import format_label
        return format_label(self.key) if self.key else ''

    def channel_words(self, channel_id) -> str:
        """Why a channel is passed over, for its row in a game's channel list."""
        from .channel_groups import format_label
        k = self.measured_of.get(channel_id)
        side = 'A recording' if self.choice.side == SIDE_RECORD else 'The IPTV output'
        return (f'{side} takes {format_label(self.key)} for this game ({self.choice.label}), and this '
                f'channel measured {format_label(k) if k else "another format"}.')

    def words(self) -> str:
        """The side's choice in one sentence: what format it lands on and why, and what it passes
        over. Every state is named."""
        label = self.choice.label
        if not self.choice.filters:
            return f'{label}: no channel is passed over for its format.'
        if self.choice.quality == QUALITY_FORMAT and self.choice.fmt is None:
            return f'{label}: no format is chosen yet, so nothing is passed over.'
        if self.key is None:
            return (f'{label}: {self.rationale or "no channel carrying this game has a measured picture yet"}, '
                    f'so nothing is passed over until a check measures one.')
        head = f'{label}: {self.format_words()}, {self.rationale}.'
        if self.override:
            take = 'a recording takes' if self.choice.side == SIDE_RECORD else 'it plays'
            return f'{head} Every channel left measured another format, so {take} the best of them anyway.'
        if self.passed:
            n = len(self.passed)
            return (f'{head} {counted(n, "channel")} measured in another format {"is" if n == 1 else "are"} '
                    f'passed over; a channel never checked is still used.')
        return f'{head} No channel here measured another format.'

    def extra(self) -> dict:
        """What an event's `extra` keeps of it."""
        return {'side': self.choice.side, 'quality': self.choice.quality,
                'format': format_text(self.key) if self.key else None, 'override': self.override,
                'passed_channel_ids': sorted(self.passed_ids)}


def _rationale(quality, entry, formats) -> str:
    """Why the strategy landed where it did, in a clause after the format's name."""
    n = f'{counted(formats, "format")} measured on this game\'s channels'
    if quality == 'highest_resolution':
        return f'the largest picture of {n}'
    if quality == 'highest_bitrate':
        return f'the highest median bitrate of {n}'
    if quality == 'most_channels':
        return f'measured on the most channels ({entry["rank_count"]}) of {n}'
    if quality == 'balanced':
        return f'the highest bitrate of the formats on at least 60% as many channels as the most common, of {n}'
    raise ValueError(f'a quality _rationale() does not name: {quality!r}')


def judge(choice: Choice, channels, latest_by_channel, group_ids=frozenset(), window_by_channel=None,
          also_passed=frozenset(), held=frozenset()) -> Verdict:
    """`choice` over a game's `channels` (Channel rows, in their order): the format worked out over
    all of them, and the channels it passes over - not those in `group_ids`, which a group chooses
    among itself, and every one in `also_passed` (its group's own format setting passes it over).
    Zero survivors over everything handed in is the override: nothing is passed over. A channel a
    person set to be tried last, one in `held` (like a channel marked for the game), one whose check found no picture, or measured in another language than the
    wanted one, has no say in the format and is never one of the survivors, so
    it cannot be what every other channel is passed over for; its own place, after them all, is
    the caller's order (dev/changelog/2388). Pure/DB-free apart from the group engine's late
    imports; the caller supplies the tests (load_tests())."""
    from .audio_language import other_ids
    from .channel_avoids import tried_last
    from .channel_groups import filter_by_format, format_key, plan_format_selection
    from .test_lookup import no_picture
    channels = [c for c in channels if c is not None]
    measured_of = {c.id: k for c in channels if (k := format_key(latest_by_channel.get(c.id))) is not None}
    v = Verdict(choice, measured_of=measured_of)
    also = [c for c in channels if c.id in also_passed and c.id not in group_ids]
    everyone = channels
    channels = [c for c in channels if not tried_last(c) and c.id not in held and not no_picture(latest_by_channel.get(c.id))] or channels
    other = other_ids([c.id for c in channels], latest_by_channel)
    channels = [c for c in channels if c.id not in other] or channels
    if not choice.filters:
        return _with_also(v, channels, also)
    if choice.quality == QUALITY_FORMAT:
        v.key = choice.fmt
        v.formats = len({measured_of[c.id] for c in channels if c.id in measured_of})
        v.rationale = 'the format chosen for this league'
        if v.key is None:
            return _with_also(v, channels, also)
    else:
        plan = plan_format_selection(channels, latest_by_channel, window_by_channel=window_by_channel)
        entry = plan['strategies'][choice.quality]
        v.formats = len(plan['buckets'])
        if entry['key'] is None:
            v.rationale = 'no channel carrying this game has a healthy measured picture yet'
            return _with_also(v, channels, also)
        v.key = entry['key']
        v.rationale = _rationale(choice.quality, entry, v.formats)
    singles = [c for c in channels if c.id not in group_ids]
    sel = filter_by_format(singles, v.key, latest_by_channel)
    dropped = {c.id for c in sel.filtered} if not sel.override else {c.id for c in singles if
                                                                       measured_of.get(c.id) not in (None, v.key)}
    dropped |= {c.id for c in also}
    if dropped and dropped >= {c.id for c in channels}:
        v.override = True
        return v
    v.passed = [c for c in everyone if c.id in dropped]
    return v


def _with_also(v: Verdict, channels, also) -> Verdict:
    """`v` passing over `also` (a group's own setting), unless that is every channel handed in."""
    if also and {c.id for c in channels} - {c.id for c in also}:
        v.passed = list(also)
    return v


def load_window(channel_ids, choice: Choice, cfg: dict):
    """The recency window judge() ranks bitrate on (channel_groups.format_buckets), for a strategy
    that ranks on bitrate only, else None. One query at most."""
    from .channel_groups import bitrate_window_days
    from .test_lookup import recent_tests_by_channel
    if choice.quality not in _BITRATE_QUALITIES or not channel_ids:
        return None
    return recent_tests_by_channel(sorted(set(channel_ids)), bitrate_window_days(cfg))


def load_tests(channel_ids, choice: Choice, cfg: dict) -> tuple:
    """(latest test by channel, recent tests by channel or None) for judge(), nothing at all under
    no format preference. One or two queries."""
    from .test_lookup import latest_tests_by_channel
    if not choice.filters:
        return {}, None
    return latest_tests_by_channel(sorted(set(channel_ids))), load_window(channel_ids, choice, cfg)


def measured_formats(league_ids, now, days: int = FORMATS_DAYS) -> list:
    """[(format key, channel count)] of the formats measured by the latest health check of each
    channel matched to these leagues' games from `days` back to the schedule's end, most channels
    first: what "A format you choose" offers. None for `league_ids` is every league. Two queries."""
    from datetime import timedelta
    from . import db
    from .channel_groups import format_key
    from .database import SPORTS_MATCH_KIND_TEAM_CHANNEL, ChannelTest, SportsEvent, SportsMatch
    from .test_lookup import latest_tests_by_channel
    # The row each matched provider channel shows as: copies of one stream read the same test.
    q = (db.session.query(SportsMatch.channel_id).join(SportsEvent, SportsEvent.id == SportsMatch.event_id)
         .filter(SportsMatch.channel_id.isnot(None), SportsMatch.kind != SPORTS_MATCH_KIND_TEAM_CHANNEL)
         .filter(SportsEvent.start_at >= now - timedelta(days=days)).distinct())
    if league_ids is not None:
        if not league_ids:
            return []
        q = q.filter(SportsEvent.league_id.in_(list(league_ids)))
    ids = [cid for (cid,) in q]
    counts = {}
    # One count per test: copies of one provider stream read the same test
    # (app/test_lookup.py), and a format several accounts carry is still one format seen once.
    latest = latest_tests_by_channel(ids, columns=(ChannelTest.status, ChannelTest.resolution, ChannelTest.fps,
                                                    ChannelTest.audio_language, ChannelTest.extra_tracks))
    for t in {t.id: t for t in latest.values()}.values():
        k = format_key(t)
        if k is not None:
            counts[k] = counts.get(k, 0) + 1
    from .channel_groups import resolution_pixels
    return sorted(counts.items(), key=lambda kv: (-kv[1], -resolution_pixels(kv[0][0]), -kv[0][1]))
