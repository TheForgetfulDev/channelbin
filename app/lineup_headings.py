"""Headings a lineup spells as channels: one stream listed again and again under names that are
not its own (dev/changelog/2471, DESIGN-channel-hiding.md 9e).

A curator who wants "ALABAMA" above the Alabama stations puts a line there with a stream borrowed
from anywhere. The name is an ordinary word, so no pattern catches it; what gives it away is the
stream, which that lineup lists under a great many different names. The hide rule of target
`lineup_repeat` holds the limit, and this module answers which lines it hides. It reads and
decides; provider_lineups._hide_entries() is what writes.

* Asked of one lineup at a time, by the stream id in the line's URL. The logins of one provider
  share that id and the lineup is the provider's, so more accounts never raise the count.
* A line stays when its name is the one an account gives the stream, both compared under
  channel_groups.normalize_channel_name(). The match is exact on purpose: sharing a word would
  keep "FOOTBALL" on any channel with football in its name.
* A stream can be left with no line that is shown: its own name is on no line, or only on one
  another rule hides. Unless another lineup shows it, its channel is then hidden from search, so
  the rule's preview names each one and a lineup's activity says when it happens."""
from typing import NamedTuple

from sqlalchemy import and_, func, or_, select

from . import db, kept_facts
from .database import (Account, Channel, HIDE_TARGET_LINEUP_REPEAT,
                       LINEUP_CONVERSION_ENDED, LineupConversion, ProviderLineup,
                       ProviderLineupEntry)
from .db_utils import chunked

#: The limit a new install starts with. Measured 2026-12-30 over two real lineups: streams used
#: for headings had 32 to 52 names, and the most any real channel had was 7.
DEFAULT_LIMIT = 20


class Line(NamedTuple):
    id: int
    name: str
    #: The rule hides it: over the limit and not the stream's own name. A person's answer and
    #: the other rules are not asked here.
    heading: bool
    hidden: bool
    reason: str | None
    override: bool | None

    @property
    def newly(self) -> bool:
        """Whether this rule is what hides it: not a person's answer, nor another rule's."""
        return (self.heading and self.override is None
                and (not self.hidden or self.reason == HIDE_TARGET_LINEUP_REPEAT))

    @property
    def stays(self) -> bool:
        """Whether the line is shown with the rule on."""
        if self.override is not None:
            return self.override is False
        return not self.heading and (not self.hidden or self.reason == HIDE_TARGET_LINEUP_REPEAT)


class Stream(NamedTuple):
    key: str
    #: What the accounts call it, or None when no account carries it.
    name: str | None
    names: int
    lines: list


def _name_key(name) -> str:
    """A name as this compares it. A name the shared normalization leaves nothing of (one in a
    script it does not keep) is compared as written."""
    from .channel_groups import normalize_channel_name
    return normalize_channel_name(name) or (name or '').strip().casefold()


def _account_names(lineup: ProviderLineup, keys) -> dict:
    """{stream id: [each name the lineup's own accounts give it]}. An account that is becoming a
    lineup is left out: its list is the curator's, so its names are the headings themselves."""
    accounts = [Channel.account_id == lineup.owner_account_id]
    if lineup.owner_provider_id is not None:
        accounts = [Channel.account_id.in_(
            select(Account.id).where(
                Account.provider_id == lineup.owner_provider_id,
                Account.id.notin_(select(LineupConversion.account_id).where(
                    LineupConversion.phase.notin_(LINEUP_CONVERSION_ENDED)))))]
    out = {}
    for chunk in chunked(sorted(keys), 900):
        for key, name in db.session.execute(
                select(Channel.provider_stream_id, Channel.name)
                .where(Channel.provider_stream_id.in_(chunk), *accounts)
                .order_by(Channel.id)):
            names = out.setdefault(key, [])
            if name and name not in names:
                names.append(name)
    return out


def find(lineup: ProviderLineup, limit: int) -> list:
    """The lineup's streams listed under more than `limit` different names, most names first."""
    entry = ProviderLineupEntry
    different = func.count(func.distinct(func.lower(func.trim(entry.name))))
    over = dict(db.session.execute(
        select(entry.stream_key, different)
        .where(entry.lineup_id == lineup.id, entry.stream_key.isnot(None))
        .group_by(entry.stream_key).having(different > limit)).all())
    if not over:
        return []
    called = _account_names(lineup, over)
    own = {key: {_name_key(n) for n in called.get(key, ())} for key in over}
    lines = {key: [] for key in over}
    for chunk in chunked(sorted(over), 900):
        for r in db.session.execute(
                select(entry.id, entry.stream_key, entry.name, entry.hidden, entry.hidden_reason,
                       entry.hidden_override)
                .where(entry.lineup_id == lineup.id, entry.stream_key.in_(chunk))
                .order_by(entry.position, entry.id)):
            lines[r.stream_key].append(
                Line(r.id, r.name, _name_key(r.name) not in own[r.stream_key], bool(r.hidden),
                     r.hidden_reason, r.hidden_override))
    return [Stream(key, (called.get(key) or [None])[0], over[key], lines[key])
            for key in sorted(over, key=lambda k: (-over[k], k))]


def heading_ids(lineup: ProviderLineup, limit: int) -> list:
    """The ids of the lines the rule hides, whatever a person or another rule says of them."""
    return [line.id for stream in find(lineup, limit) for line in stream.lines if line.heading]


def is_stale(lineup: ProviderLineup, limit: int) -> bool:
    """Whether the lines this rule hides are not the ones it should: what the accounts call a
    stream has changed since the last pass."""
    entry = ProviderLineupEntry
    now = set(db.session.execute(
        select(entry.id).where(entry.lineup_id == lineup.id,
                               entry.hidden_reason == HIDE_TARGET_LINEUP_REPEAT)).scalars())
    return now != {line.id for s in find(lineup, limit) for line in s.lines if line.newly}


def _shown_by_others(lineup: ProviderLineup, keys, headings=None) -> set:
    """Which of these stream ids another enabled lineup of the same owner shows a line for: the
    channel is then named there and stays in search. As the lines are now, or, with `headings`
    (the ids a limit would hide), as they would be."""
    entry = ProviderLineupEntry
    others = select(ProviderLineup.id).where(
        ProviderLineup.enabled, ProviderLineup.id != lineup.id,
        ProviderLineup.owner_provider_id.is_not_distinct_from(lineup.owner_provider_id),
        ProviderLineup.owner_account_id.is_not_distinct_from(lineup.owner_account_id))
    shown = entry.hidden.is_(False)
    if headings is not None:
        shown = or_(shown, and_(entry.hidden_reason == HIDE_TARGET_LINEUP_REPEAT,
                                entry.hidden_override.is_(None)))
    out = set()
    for chunk in chunked(sorted(keys), 900):
        for r in db.session.execute(
                select(entry.id, entry.stream_key, entry.hidden_override)
                .where(entry.lineup_id.in_(others), entry.stream_key.in_(chunk), shown)):
            if headings is None or r.hidden_override is False or r.id not in headings:
                out.add(r.stream_key)
    return out


def preview(limit: int) -> dict:
    """What a limit hides, for the rule's form and its row in the list: one item per stream over
    it, with the names hidden, the names still shown and what the accounts call it, and the
    totals. `left_out` is a stream no lineup would show a line for, whose channel search then
    hides. Enabled lineups only."""
    found = [(lineup, find(lineup, limit)) for lineup in db.session.execute(
        select(ProviderLineup).where(ProviderLineup.enabled)
        .order_by(ProviderLineup.name, ProviderLineup.id)).scalars().all()]
    headings = {line.id for _lu, over in found for s in over for line in s.lines if line.heading}
    streams, lineups = [], []
    for lineup, over in found:
        bare = {s.key for s in over if not any(line.stays for line in s.lines)}
        elsewhere = _shown_by_others(lineup, bare, headings) if bare else set()
        for s in over:
            hides = [line.name for line in s.lines if line.newly]
            if hides and lineup.name not in lineups:
                lineups.append(lineup.name)
            streams.append({'lineup': lineup.name, 'name': s.name or s.lines[0].name,
                            'names': s.names, 'lines': len(hides),
                            'left_out': s.key in bare - elsewhere,
                            'hides': list(dict.fromkeys(hides)),
                            'keeps': list(dict.fromkeys(
                                line.name for line in s.lines if line.stays))})
    return {'streams': streams, 'lineups': lineups, 'lines': sum(s['lines'] for s in streams)}


def totals(limit: int) -> dict:
    """preview()'s line count and lineups, kept until something it reads is written: what the
    rules list shows on every load."""
    def read():
        found = preview(limit)
        return {'lines': found['lines'], 'lineups': found['lineups']}
    return kept_facts.kept(
        'lineup_headings', read, key=(limit,), max_age=300,
        reads=('provider_lineups', 'provider_lineup_entries', 'channels.name',
               'channels.provider_stream_id', 'accounts.provider_id', 'lineup_conversions'))


def left_with_no_line(lineup: ProviderLineup) -> set:
    """The stream ids whose channel search hides because of this rule: every line this lineup
    has for it is hidden, at least one by the rule, and no other enabled lineup of the owner
    shows one. Read from what the lines hold now; none for a lineup that is switched off."""
    if not lineup.enabled:
        return set()
    entry = ProviderLineupEntry
    bare = set(db.session.execute(
        select(entry.stream_key)
        .where(entry.lineup_id == lineup.id, entry.stream_key.isnot(None))
        .group_by(entry.stream_key)
        .having(and_(func.sum(entry.hidden.is_(False)) == 0,
                     func.sum(func.coalesce(entry.hidden_reason == HIDE_TARGET_LINEUP_REPEAT, 0))
                     > 0))).scalars())
    return bare - _shown_by_others(lineup, bare) if bare else bare


def names_of(lineup: ProviderLineup, keys) -> list:
    """What to call each of these streams in a sentence: the accounts' name for it, or the first
    line's when no account carries it."""
    called = {key: names[0] for key, names in _account_names(lineup, keys).items() if names}
    entry = ProviderLineupEntry
    for chunk in chunked(sorted(set(keys) - set(called)), 900):
        for key, name in db.session.execute(
                select(entry.stream_key, entry.name)
                .where(entry.lineup_id == lineup.id, entry.stream_key.in_(chunk))
                .order_by(entry.position, entry.id)):
            called.setdefault(key, name)
    return [called[key] for key in sorted(keys)]
