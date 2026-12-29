"""Matching TheSportsDB's events to the guide rows that carry them (dev/docs/DESIGN-sports-data.md 6, 7).

It reads only local tables and makes no call to TheSportsDB. A match is what the provider's text
claims, not what the stream carries, and every one stores its strength and a sentence saying why.

The rules, in short. A matchup row needs the league (a match term in its text, or a category a person
tied to the league), both teams, and a start inside 13 hours of the event's listed start; the time
then sets only strength and first-or-replay, never which game it is (6.3). A row that names no league
at all may take it from its two teams instead, when both face off by full names no other followed
league's team has (PairListings, dev/changelog/2083). A field event, such as a
race, is matched on the league and its local date, and its name only tells a match strong from weak
(6.4). The title and sub-title are what is read: the description is where every wide false match
came from. The one exception is a game's listing whose title names the league and no team, where the
description's opening clause (`The Detroit Lions host the Tampa Bay Buccaneers in ...`) is read for
the two teams and nothing else: on two of prod's accounts every local station named its game only
there (6.7, dev/changelog/1680).

One run takes an admission ticket and works one league at a time: one query for the league's rows,
then one event at a time, each in its own commit with a pause after it, so a big import is not
followed by a burst of writes (6.6).
"""
import json
import logging
import re
import time as time_mod
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from sqlalchemy import and_, or_

from . import admission, channel_avoids, db, event_channels, event_names, sports_skips, sports_words
from .duplicate_streams import own_key
from .database import (
    Account, Channel, EPGEntry, ProviderChannel, SPORTS_AIRING_FIRST, SPORTS_AIRING_REPLAY, SPORTS_AIRING_UNKNOWN,
    SPORTS_MATCH_KIND_CHANNEL_NAME, SPORTS_MATCH_KIND_GUIDE, SPORTS_MATCH_KIND_TEAM_CHANNEL, SPORTS_MATCH_STRONG, SPORTS_MATCH_WEAK, SportsEvent, SportsLeague,
    SportsLeagueCategory, SportsMatch, SportsState, SportsTeam,
)
from .db_utils import chunked, in_ids, retry_on_locked
from .fmt_utils import counted
from .program_titles import strip_marks, title_key
from .us_states import state_spellings
from .tz_utils import format_local, get_display_tz, is_24h

log = logging.getLogger(__name__)

#: Which game a row is: league and both teams within this much of TheSportsDB's start (6.3). 13 and
#: not 12, since an AM/PM typo lands at exactly 12 and a row a few minutes late would fall outside.
WINDOW = timedelta(hours=13)
#: A row this far before the start is a placeholder (`NFL | 09 - 1pm Broncos at Panthers`, listed
#: every 2 hours for days), unless the event's time disagrees with the guide.
EARLY_LIMIT = timedelta(minutes=90)
#: Within this, a trusted league's time agrees; up to OFF_LIMIT off is weak, naming how far.
AGREE = timedelta(minutes=5)
OFF_LIMIT = timedelta(minutes=90)
#: Except a listing starting up to this long before TheSportsDB's start that runs on past it for at
#: least a game listing's length (the league's own, app/sports_skips.py): the game's channel opening
#: early, which carries the game and stays strong (_judge_matchup). Texans at Steelers had 113
#: channels listing it from 8:10 PM against 2 at TheSportsDB's 8:20. Chosen on the sports bench over
#: three saved guides (dev/changelog/1853): 30 minutes gave every game short of channels its block;
#: 90 added only Chiefs at Rams' 7:00 PM block and an NBA game's, each already on over 100 channels.
EARLY_CARRY = timedelta(minutes=30)
#: A guide start further than this from TheSportsDB's start: its time disagrees. A start inside it
#: always wins over one outside it (_guide_start).
DISAGREE = timedelta(minutes=90)
#: A start counts as marked live when at least this share of the streams listing it are. One marked
#: listing once made a whole start live: 2 marked channels of a 162-channel pre-session block at
#: 8:15 AM outranked the 100 marked channels at Abu Dhabi Qualifying's 8:55 AM (dev/changelog/2218).
LIVE_SHARE = 0.25
#: A start that far off is believed only when it is marked live or listed on at least this many
#: streams: one unmarked listing hours away is an event channel's placeholder (dev/changelog/1620),
#: however many accounts carry that channel (dev/changelog/1881).
FAR_MIN_CHANNELS = 2
#: In a league not trusted, listings at TheSportsDB's time check a game's time only on at least this
#: share of the streams at its most listed other start (_voters). Chosen from one snapshot in channel
#: rows (dev/changelog/1846): Texans at Steelers' 2 against 113 was 2%, every other game 17% or more.
#: Counted in streams since dev/changelog/1881; the closest game on the 2026-12-04 guide was 160%.
ON_TIME_MIN_SHARE = 0.10
#: A guide start this close to TheSportsDB's previous start, and closer to it than to the new one,
#: is the guide still listing a game TheSportsDB has moved (dev/changelog/1623). Mavericks-Warriors
#: moved from 9:30 to 8:00 PM ET and ESPN went on listing it at 9:35.
BEHIND_NEAR = timedelta(minutes=30)
#: The furthest a game that has started can be moved and still be the same airing running late
#: (kept_start, dev/changelog/1632). The longest rain delays mid-event run a few hours, and a delayed
#: three-hour listing then still ends inside sports_feed.MAX_LENGTH, so a sports channel and a
#: recording agree on its end. A bigger move is a new date.
MAX_DELAY = timedelta(hours=6)
#: A field event's day, from its local date, wide enough for any timezone (6.4).
BAND_MARGIN = timedelta(hours=12)
#: How long an event is taken to last where nothing says, for reading a channel's name beside it
#: (_event_spans). Not the shortest listing a game or race may have, which is the league's own
#: (app/sports_skips.py, dev/changelog/1634).
MIN_GAME_MINUTES = 90
MIN_RACE_MINUTES = 120
TRUST_KEEP = 30
TRUST_MIN_SAMPLE = 10
TRUST_SHARE = 0.9
#: Between one event's write and the next, so a big run is spread out rather than a burst.
PAUSE_SECONDS = 0.5
#: How far back a run looks: the window behind a game that started 2 hours ago (6.6).
LOOKBACK = timedelta(hours=2) + WINDOW
RETRY_MINUTES = 5

#: Words that say nothing about which race a row is (6.4).
_RACE_FILLER = frozenset('live new race series cup championship the at from in on of and coverage motor '
                         'motorsport motorsports racing nascar fia world'.split())

#: What a field event, or a listing of one, is: the race itself or one of the sessions TheSportsDB
#: lists as its own event on the race weekend (dev/changelog/1633). Every value is named where it is
#: read. Worked out from the name each time, never stored: it is the name's to say.
SESSION_RACE = 'race'
SESSION_SPRINT = 'sprint'
SESSION_PRACTICE = 'practice'
SESSION_QUALIFYING = 'qualifying'
SESSION_SPRINT_QUALIFYING = 'sprint_qualifying'
SESSION_SHOOTOUT = 'shootout'
SESSION_LABELS = {SESSION_RACE: 'race', SESSION_SPRINT: 'sprint', SESSION_PRACTICE: 'practice',
                  SESSION_QUALIFYING: 'qualifying', SESSION_SPRINT_QUALIFYING: 'sprint qualifying',
                  SESSION_SHOOTOUT: 'shootout'}
#: The kinds matched as sessions rather than races.
SESSIONS = frozenset({SESSION_SPRINT, SESSION_PRACTICE, SESSION_QUALIFYING, SESSION_SPRINT_QUALIFYING,
                      SESSION_SHOOTOUT})
#: The sessions a rule records only when it asks for them. A sprint is a race, and is recorded as one.
NOT_RACES = frozenset({SESSION_PRACTICE, SESSION_QUALIFYING, SESSION_SPRINT_QUALIFYING, SESSION_SHOOTOUT})
#: Read in this order: a sprint's qualifying is neither qualifying nor the sprint. `sprint cup` is
#: NASCAR's old series name, never a sprint.
_SESSION_KINDS = (
    (SESSION_SPRINT_QUALIFYING, re.compile(r'\bsprint (?:qualifying|qualification|quali|shootout)\b')),
    (SESSION_SHOOTOUT, re.compile(r'\bshootout\b')),
    (SESSION_QUALIFYING, re.compile(r'\b(?:qualifying|qualification|quali)\b')),
    (SESSION_PRACTICE, re.compile(r'\b(?:practice|fp ?[1-9])\b')),
    (SESSION_SPRINT, re.compile(r'\bsprint\b(?! cup)')),
)
_PRACTICE_NUMBER = re.compile(r'\b(?:practice|fp) ?([1-9])\b|\b([1-9])(?:st|nd|rd|th) (?:free )?practice\b')
#: `P2` is Practice 2 in a motorsport guide listing (`FIA Formula 1: Las Vegas P2`), and only there:
#: a padel tournament's tier is `P1` and a show's second part `P2`, so it is read only for a guide
#: row of a motorsport league, never for an event's or a channel's name (dev/changelog/1662).
_SHORT_PRACTICE = re.compile(r'\bp([1-3])\b')
#: Supercars' `Qualifying Race 35`, `Top 10 Shootout Race 36`.
_RACE_NUMBER = re.compile(r'\brace (\d+)\b')
#: Words a session's name and its listings share whichever session it is, read past when comparing
#: which race weekend they name.
_SESSION_FILLER = frozenset('practice free qualifying qualification quali shootout sprint top ten session'.split())
_SESSION_TOKEN = re.compile(r'^(?:\d+|\d+(?:st|nd|rd|th)|fp\d)$')
#: How the guide spells a word TheSportsDB writes out: `Las Vegas F1 GP` is the Las Vegas Grand Prix.
_RACE_SPELLINGS = {'gp': ('grand', 'prix')}


@dataclass(frozen=True)
class Session:
    kind: str
    #: Practice 2's 2, or the race a Supercars session is for; None when the text gives none.
    number: int | None = None


def session_of(text: str, short: bool = False) -> Session:
    """The session normalized text names, SESSION_RACE when it names none. `short` also reads a
    practice by its short name, `p2` (_SHORT_PRACTICE)."""
    for kind, pattern in _SESSION_KINDS:
        if pattern.search(text):
            found = (_PRACTICE_NUMBER if kind == SESSION_PRACTICE else _RACE_NUMBER).search(text)
            number = next((int(g) for g in found.groups() if g), None) if found else None
            return Session(kind, number)
        if kind == SESSION_PRACTICE and short and (found := _SHORT_PRACTICE.search(text)):
            return Session(SESSION_PRACTICE, int(found.group(1)))
    return Session(SESSION_RACE)


def event_session(event) -> Session:
    """What a stored event is. A game between two teams is never a session."""
    if event.home_team_id or event.away_team_id:
        return Session(SESSION_RACE)
    return session_of(normalize(event.name))
#: A listing of a game already played, which a lookup by name would ask about on the wrong day. Read
#: only where a lookup is queued: a replay of a stored game still matches it, as a replay (6.5).
_RERUN = re.compile(r'\b(replay|rewind|encore|classics?)\b')
_YEAR = re.compile(r'\b(19\d\d|20\d\d)\b')
#: One word each for the sports a provider's sports channels carry. A league's category says which
#: channels carry it, not that every listing on them is its game: prod's "College Football Package"
#: carries college basketball, volleyball and soccer too (dev/docs/BUGS.md 2026-11-14 @ 11:28:49 am).
_SPORT_WORDS = frozenset('basketball baseball softball volleyball hockey soccer football lacrosse rugby cricket '
                         'wrestling tennis golf gymnastics swimming'.split())
#: A league whose name says one of these is one of schools (LeagueText.schools).
_SCHOOL_WORDS = frozenset(('ncaa', 'college'))
_NOT_WORD = re.compile(r"[^\w']+")
#: `&` is read as `and`, the way TheSportsDB spells `Texas A and M` and a guide `Texas A&M`.
_SPELLING = str.maketrans({'’': "'", '‘': "'", '`': "'", '&': ' and '})


def normalize(text: str | None) -> str:
    """Text as matching reads it: the providers' marks off, accents folded, casefolded, and anything
    but letters, digits and apostrophes turned to spaces, so `Dallas 🏈 [NFL] Cowboys` reads as
    `dallas nfl cowboys` and `Montréal` as `montreal`. Marks come off before folding, since folding
    turns `ᴸᶦᵛᵉ` into the word `live`."""
    text = strip_marks(text).translate(_SPELLING)
    text = ''.join(ch for ch in unicodedata.normalize('NFKD', text) if not unicodedata.combining(ch))
    text = _NOT_WORD.sub(' ', text.casefold()).replace('_', ' ')
    return ' '.join(text.split())


def _has(haystack: str, phrase: str) -> bool:
    """Whole words only: `nfl` is not in `unflagged`."""
    return bool(phrase) and f' {phrase} ' in f' {haystack} '


# ---------------------------------------------------------------------------
# Trust (7)
# ---------------------------------------------------------------------------

def league_trusted(league) -> bool:
    """Whether a league's start times can be believed: at least 10 events measured and 90% of them
    within 5 minutes of the guide. A league not yet measured is not trusted, the safe side."""
    sample, agreed = league.trust_sample or 0, league.trust_agreed or 0
    return sample >= TRUST_MIN_SAMPLE and agreed >= TRUST_SHARE * sample


def combined_airing(airings) -> str:
    """One listing's airing from what its matches say on each channel that carries it: a first airing
    if any channel's match says so, a replay only when every one does, and doubt otherwise. Doubt is
    never skipped (6.5), so a listing reads as a replay only when nothing argues against it."""
    seen = set(airings)
    if SPORTS_AIRING_FIRST in seen:
        return SPORTS_AIRING_FIRST
    if seen == {SPORTS_AIRING_REPLAY}:
        return SPORTS_AIRING_REPLAY
    return SPORTS_AIRING_UNKNOWN


def time_disagrees(event) -> bool:
    """Most of the event's channels list it more than 90 minutes from TheSportsDB's start (6.5)."""
    return (event.start_at is not None and event.guide_start is not None
            and abs(event.guide_start - event.start_at) > DISAGREE)


# ---------------------------------------------------------------------------
# What a league and its teams look like in text
# ---------------------------------------------------------------------------

@dataclass
class TeamText:
    names: list
    city: str = ''
    #: TheSportsDB's full name for the team, normalized, each way a state in it is written: the
    #: only names a row with no league may take its league from (PairListings).
    full: tuple = ()


@dataclass
class LeagueText:
    league: SportsLeague
    terms: list
    #: What the SQL may narrow on: LIKE compares raw text, so it is given ASCII runs that both a
    #: folded and an accented spelling contain (_like_needles).
    needles: list
    #: category name -> is_replay, for this league's tied categories.
    categories: dict
    #: Normalized terms and tied category names of every other league.
    other_terms: list
    other_categories: set
    teams: dict = field(default_factory=dict)
    #: The words of the league's own sport, read once from league.sport.
    own_sport: frozenset | None = None
    #: Every stored team's normalized names, this run's games or not: what tells a team's name from
    #: a piece of a longer one (_standing_spans).
    every_name: frozenset = frozenset()
    #: The words and lengths that keep a listing out (app/sports_skips.py), read once per run.
    skips: sports_skips.Skips = None
    #: Every name and city of a team in another followed league's stored games: a full name that is
    #: one of these never says this league (PairListings.foreign_to()).
    foreign: frozenset = frozenset()
    #: {event id: the bowl's short name, normalized (`gasparilla bowl`)} for this run's games an
    #: outside source names a bowl for (_load_bowls).
    bowls: dict = field(default_factory=dict)
    #: {provider channel id: the tied category whose line shares an event id with one of its own}
    #: (_load_shared_ids).
    shared: dict = field(default_factory=dict)
    _longer: dict = field(default_factory=dict)

    @property
    def schools(self) -> bool:
        """The league's teams are schools (`NCAA Division 1 Football`), whose full name TheSportsDB
        gives as the school alone (`Duke`, `UAB`), which every sport the school plays shares."""
        return any(w in _SCHOOL_WORDS for w in normalize(self.league.name).split())

    def pair_may_say(self, text: str, category: str | None) -> bool:
        """A row may take this league from its two teams (6.3, dev/changelog/2083): it names no
        league, this one's or another's, sits in no league's tied category, and names no sport but
        sport_words(), so none when the league's sport is not known, and never the `football` a
        soccer league allows elsewhere: ESPN+'s `Football: <school> vs. <school>` is American
        football. Read only once evidence() has found nothing."""
        own = self.sport_words()
        return (not any(_has(text, t) for t in self.terms) and not any(_has(text, t) for t in self.other_terms)
                and category not in self.categories and category not in self.other_categories
                and not any(w in _SPORT_WORDS and w not in own for w in text.split()))

    def longer_names(self, phrase: str) -> tuple:
        """The stored team names that hold `phrase` as whole words and more: `texas tech` and
        `north texas` for `texas`. Worked out once per phrase."""
        got = self._longer.get(phrase)
        if got is None:
            got = self._longer[phrase] = tuple(n for n in self.every_name if n != phrase and _has(n, phrase))
        return got

    def evidence(self, text: str, category: str | None) -> str | None:
        """'text' or 'category' for this league, or None. A row that names another league and not
        this one, or sits only in another league's category, is never this league's (6.3)."""
        if any(_has(text, t) for t in self.terms):
            return 'text'
        if any(_has(text, t) for t in self.other_terms):
            return None
        if category is not None and category in self.categories and not self.names_other_sport(text):
            return 'category'
        return None

    def name_evidence(self, text: str, category: str | None) -> str | None:
        """evidence(), or 'sport' for a channel name that names the league's own sport and no other
        sport or league: ESPN+'s `Football: Duke vs. #7 Miami`, Flo's `football: Maine vs UAlbany`.
        Read for a game's name only, where both teams must face off in it, and never for a race: a
        tour's `Golf: ...` names would all read as the one tournament of the day (dev/changelog/1562)."""
        found = self.evidence(text, category)
        if (found is not None or any(_has(text, t) for t in self.other_terms) or self.names_other_sport(text)
                or category in self.other_categories):
            return found
        return 'sport' if any(w in self.sport_words() for w in text.split()) else None

    def sport_words(self) -> frozenset:
        """The words of the league's sport as TheSportsDB spells it that name a sport: `football` for
        American Football, `soccer` for Soccer. Never the `football` names_other_sport() allows a
        soccer league, or every soccer league would read ESPN+'s college football names."""
        return frozenset(normalize(self.league.sport).split()) & _SPORT_WORDS

    def names_other_sport(self, text: str) -> bool:
        """The row's text names a sport that is not this league's: `College Basketball` on a channel
        in a college football category. A league whose sport is not known reads nothing here."""
        own = self._own_sport()
        return bool(own) and any(w in _SPORT_WORDS and w not in own for w in text.split())

    def _own_sport(self) -> frozenset:
        if self.own_sport is None:
            sport = normalize(self.league.sport).split()
            self.own_sport = frozenset(sport) | (frozenset({'football'}) if 'soccer' in sport else frozenset())
        return self.own_sport


_ASCII_RUN = re.compile(r'[A-Za-z0-9]+')


def _like_needles(term: str) -> set:
    """The longest plain-ASCII run of the term as typed and as folded. LIKE sees the raw title, so a
    folded `serie a` alone would miss `Série A`, and the raw `Série` alone would miss `Serie A`;
    `rie` and `serie` between them catch both. A needle only narrows the scan, so a broad one costs
    rows read, never a match (the whole-word check is in Python). The one spelling it cannot predict
    is an accent the term lacks (`Serie` against a guide's `Série`); adding that spelling as a term
    is the fix, which is what editing a league's terms is for (5.1)."""
    out = set()
    for form in (term, normalize(term)):
        runs = _ASCII_RUN.findall(form)
        if runs:
            out.add(max(runs, key=len).lower())
    return out


def _league_text(league: SportsLeague, others: list, categories: list, skip_rules=None) -> LeagueText:
    raw = [t for t in json.loads(league.match_terms or '[]') if t and normalize(t)]
    terms = [normalize(t) for t in raw]
    needles = sorted({n for t in raw for n in _like_needles(t)})
    mine = {c.category_name: c.is_replay for c in categories if c.league_id == league.id}
    other_terms = sorted({normalize(t) for o in others for t in json.loads(o.match_terms or '[]')} - set(terms))
    other_cats = {c.category_name for c in categories if c.league_id != league.id} - set(mine)
    return LeagueText(league, terms, needles, mine, [t for t in other_terms if t], other_cats,
                      skips=(skip_rules or sports_skips.BUILTIN).of(league.tsdb_id))


def leagues_for_listing(title, sub_title, category) -> list:
    """The leagues a listing belongs to by the matcher's own league rule (6.3): a match term in its
    title or episode name, or a category a person tied to the league. One query per table, for one
    listing; never call it per row."""
    leagues = SportsLeague.query.all()
    categories = SportsLeagueCategory.query.all()
    text = normalize(' '.join(x for x in (title, sub_title) if x))
    return [league for league in leagues
            if _league_text(league, [o for o in leagues if o.id != league.id], categories).evidence(text, category)]


def _load_teams(lt: LeagueText, events: list, every_team: bool = False):
    """Each team's names and usable city (6.2). Until a team's lookup has run only its full name from
    the event counts. A city shared by two of the league's teams, anywhere in its stored schedule and
    not only in this run's games, reads as neither. `every_team` loads all the league's stored teams
    rather than only this run's games', for finding listings of games not stored at all."""
    ids = {i for e in events for i in (e.home_team_id, e.away_team_id) if i}
    league_ids = {i for pair in db.session.query(SportsEvent.home_team_id, SportsEvent.away_team_id)
                  .filter(SportsEvent.league_id == lt.league.id).distinct().all() for i in pair if i} | ids
    if every_team:
        ids = league_ids
    rows = {t.tsdb_id: t for t in SportsTeam.query.filter(SportsTeam.tsdb_id.in_(league_ids)).all()}
    fallback = {}
    for e in events:
        fallback.setdefault(e.home_team_id, e.home_name)
        fallback.setdefault(e.away_team_id, e.away_name)
    cities = Counter()
    for tid in league_ids:
        team = rows.get(tid)
        if team is not None and team.city and team.last_looked_up is not None:
            cities[normalize(team.city)] += 1
        elif team is not None or fallback.get(tid):
            # Not looked up yet: its city is a guess, the full name less its last word, and only
            # ever counted here. Without it, `New York` would read as the Giants' city while the
            # Jets' lookup was still queued.
            words = normalize(team.full_name if team is not None else fallback[tid]).split()
            if len(words) > 1:
                cities[' '.join(words[:-1])] += 1
    every = set()
    for tid in league_ids:
        team = rows.get(tid)
        names = [fallback.get(tid) or '']
        city = ''
        if team is not None:
            names = [team.full_name] + json.loads(team.names or '[]')
            if team.last_looked_up is None:
                names = [team.full_name]
            elif team.city and cities[normalize(team.city)] == 1:
                city = normalize(team.city)
            # A person's own names count whether or not the lookup has run (set_team_names).
            names += json.loads(team.own_names or '[]')
        # `Miami (OH)` is `Miami (Ohio)` in a guide: a state in parentheses reads every way it is
        # written (dev/changelog/1662).
        names = [spelled for n in names if n for spelled in state_spellings(n)]
        folded = {normalize(n) for n in names if n and normalize(n)}
        every |= folded
        if tid in ids:
            lt.teams[tid] = TeamText(sorted(folded, key=len, reverse=True), city,
                                     _full_names(team.full_name if team is not None else fallback.get(tid)))
    lt.every_name = frozenset(every)
    lt._longer.clear()


def _full_names(full_name: str | None) -> tuple:
    """A team's full name normalized, each way a state in it is written (TeamText.full)."""
    return tuple(dict.fromkeys(n for n in (normalize(s) for s in state_spellings(full_name or '')) if n))


def _phrase_spans(text: str, phrase: str) -> list:
    """(start, end) of every whole-word mention of a normalized phrase, in normalized text or in a
    folded name that still has its punctuation."""
    words = r'\W+'.join(re.escape(w) for w in phrase.split())
    return [(m.start(), m.end()) for m in re.finditer(rf"(?<![\w']){words}(?![\w'])", text)]


def _uncovered(found: list, covers: list) -> list:
    """The spans of `found` that do not sit inside a longer span of `covers`."""
    return [s for s in found if not any(o[0] <= s[0] and s[1] <= o[1] and o != s for o in covers)]


def _standing_spans(text: str, phrases, lt: LeagueText) -> list:
    """Where `phrases` are mentioned in `text` outside every longer stored team name. A team named
    only inside another team's longer name is not named: `Texas` in `Texas Tech at Kansas State` is
    Texas Tech's, and `North Carolina` in `Duke vs. North Carolina State` is NC State's. A guide row
    and a channel name are read through this; a lookup by name (_named_pair) applies the same
    _uncovered() test among the teams its text names (dev/changelog/1578)."""
    out = []
    for phrase in phrases:
        found = _phrase_spans(text, phrase) if phrase else []
        if found:
            out += _uncovered(found, [s for n in lt.longer_names(phrase) for s in _phrase_spans(text, n)])
    return out


def _team_in(text: str, team: TeamText, lt: LeagueText) -> str | None:
    """'name' or 'city' for how a row's normalized text names the team, or None. _has() is the cheap
    test nearly every row fails; only a row that passes it is read for where the name stands."""
    if any(_has(text, n) for n in team.names) and _standing_spans(text, team.names, lt):
        return 'name'
    if team.city and _has(text, team.city) and _standing_spans(text, (team.city,), lt):
        return 'city'
    return None


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

@dataclass
class Row:
    channel_id: int
    category: str | None
    title: str
    sub_title: str | None
    start: datetime
    stop: datetime
    is_live: bool
    text: str = ''
    #: The description's first OPENING_CHARS characters, read only through _opening_teams().
    opening: str = ''
    #: The provider channel the listing is of, which a match stores (dev/changelog/2044); None,
    #: for a row built by hand, reads as the channel itself. A start's votes are counted in
    #: provider channels (_starts()).
    stream: int | None = None
    #: `category` is not the channel's own but the tied one its lineup's event id gave it
    #: (LeagueText.shared, _candidate_rows).
    by_id: bool = False

    @property
    def voter(self) -> int:
        """What one vote on a start is: the provider stream, so a stream carried on four accounts of
        one provider votes once, as a game's counts count it (dev/changelog/1879, 1881)."""
        return own_key(self.channel_id) if self.stream is None else self.stream

    @property
    def minutes(self) -> float:
        return (self.stop - self.start).total_seconds() / 60

    @property
    def keys(self) -> tuple:
        return title_key(self.title), title_key(self.sub_title)


def _filler(model=EPGEntry):
    """A listing that only repeats its channel's name: same title, no sub-title, no description. Some
    guide sources fill every hour of an event channel this way, in 2-hour blocks, so the block at the
    game's start read as its live airing and the blocks after it as replays (dev/changelog/1470). It
    says no more than the name does, so such a channel is read by its name (6.8). `model` is the
    listings table, EPGEntry or EpgAlternateEntry, whose columns are the same by design."""
    return and_(db.func.lower(db.func.trim(model.title)) == db.func.lower(db.func.trim(Channel.name)),
                db.func.coalesce(db.func.trim(model.sub_title), '') == '',
                db.func.coalesce(db.func.trim(model.description), '') == '')


def _offered():
    """A channel the user is offered: never a hidden one. Hiding decides where a channel is offered,
    and a match is an offer to record it (DESIGN-channel-hiding.md §1). A hidden channel carries no
    guide rows, so without this it read as an event channel with nothing but its name: 33 of the 85
    event channels on prod's accounts for the week of 2026-11-08 were hidden (dev/changelog/1471).

    Written as `hidden + 0` so SQLite cannot use ix_channels_standing for it. Nearly every channel is
    visible, so that index narrows nothing, and with no table statistics the planner took it anyway:
    it walked all ~200,000 visible channels and probed the matches for each, where starting from the
    matches for a page's events takes under a millisecond (dev/changelog/1495)."""
    return (db.type_coerce(Channel.hidden, db.Integer) + 0).is_(0)


def _candidate_rows(lt: LeagueText, lo: datetime, hi: datetime, model=EPGEntry, scope=()) -> list:
    """The league's rows in [lo, hi): any whose title or sub-title carries one of its terms, or on a
    channel in one of its categories, never a filler row and never on a hidden channel. LIKE only
    narrows; the whole-word check is in Python. The start_time index bounds the scan of the guide.

    A listing is its provider channel's (dev/changelog/2039), so each is read once, on the row that
    channel shows as: its lead carrier, whose name, category and hidden answer stand for the
    stream. A match stores the provider channel (Row.stream). The fold keeps a visible row ahead of a hidden one, so a lead that
    is hidden means every row of the stream is.

    `model` and `scope` are for source_games(), which reads one source's listings for one account's
    channels from either table, so its dry run reads rows by this one rule and no second spelling
    of it. A run reads the guide, EPGEntry, whole.

    A channel whose lineup line shares an event id with a line in a tied category (lt.shared) is
    read too, and a listing of it that says no league is read as in that category. The teams and
    the time still decide which game it is, if any."""
    conds = []
    for needle in lt.needles:
        conds += [model.title.ilike(f'%{needle}%'), model.sub_title.ilike(f'%{needle}%')]
    if lt.categories:
        conds.append(Channel.category_name.in_(list(lt.categories)))
    if lt.shared:
        conds.append(model.provider_channel_id.in_(sorted(lt.shared)))
    if not conds:
        return []
    rows = _rows(model, (model.start_time >= lo, model.start_time < hi, or_(*conds), *scope))
    for row in rows:
        if (row.stream in lt.shared and row.category not in lt.categories
                and row.category not in lt.other_categories and lt.evidence(row.text, None) is None):
            row.category, row.by_id = lt.shared[row.stream], True
    return rows


def _rows(model, filters) -> list:
    """[Row] for the listings `filters` pick, read on each stream's lead carrier, never a filler row
    and never on a hidden channel: what _candidate_rows() and PairListings.rows() both read."""
    q = (db.session.query(Channel.id, Channel.category_name, model.title, model.sub_title,
                          model.start_time, model.stop_time, model.is_live,
                          db.func.substr(model.description, 1, OPENING_CHARS), ProviderChannel.id)
         .join(ProviderChannel, ProviderChannel.id == model.provider_channel_id)
         .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
         .filter(*filters, ~_filler(model), _offered()))
    out = []
    for channel_id, category, title, sub_title, start, stop, is_live, opening, stream in q.all():
        row = Row(channel_id, category, title, sub_title, start, stop, bool(is_live) or _marked_live(title))
        row.text = normalize(f'{title} {sub_title or ""}')
        row.opening = opening or ''
        row.stream = stream
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# A league read from its two teams (6.3, dev/changelog/2083)
# ---------------------------------------------------------------------------

#: _JOINER as LIKE patterns, for the one read that narrows the guide to rows that could name two
#: teams side by side. They only narrow: _faces_off() is the test.
_JOINER_LIKES = ('% vs%', '% v %', '% v.%', '%versus%', '% at %', '%@%', '% x %', '%-%', '%–%', '%—%')


class PairListings:
    """The listings and channel names that may name a game by its two teams alone, read once for a
    run and shared by every league (6.3, dev/changelog/2083).

    A row naming no league may take its league from its teams: both named by TheSportsDB's full name
    for them, side by side with only a joiner between them, neither name a name or city of a team
    in another followed league. `Washington Wizards vs. Toronto Raptors` on TSN is the NBA's game,
    and no other league has either team. Narrowing each league's own query by its teams' names cost
    a LIKE per name, about 60 ms each over prod's guide, and took a run on the sports bench from 12
    to 35 seconds; one read of the rows holding a joiner, grouped by title, is about 2 seconds, and
    the names are found in Python. Only the rows of titles naming two full names are then fetched,
    by id, so a run never holds the 400,000 rows that hold a joiner.

    `model` and `scope` as for _candidate_rows(): source_games() reads one source's listings."""

    def __init__(self, now: datetime, model=EPGEntry, scope=(), teams: 'PairListings' = None):
        self.now, self.model, self.scope = now, model, tuple(scope)
        #: {team id: (its full names, every name and city it has)}
        self._teams = None
        self._by_league = None
        #: {first word: {full names starting with it}}: which names a text could hold.
        self._first = None
        self._foreign = {}
        if teams is not None:
            # Another read of the same run (one per source and table in source_games()): the teams
            # do not depend on which listings are read, so they are loaded once.
            teams._load()
            self._teams, self._by_league, self._first, self._foreign = (
                teams._teams, teams._by_league, teams._first, teams._foreign)
        self._rows = None
        self._lo = None
        self._channels = None

    def _load(self):
        if self._teams is not None:
            return
        by_league, fallback = defaultdict(set), {}
        for league_id, home, away, home_name, away_name in db.session.query(
                SportsEvent.league_id, SportsEvent.home_team_id, SportsEvent.away_team_id,
                SportsEvent.home_name, SportsEvent.away_name):
            for tid, name in ((home, home_name), (away, away_name)):
                if tid:
                    by_league[league_id].add(tid)
                    fallback.setdefault(tid, name)
        stored = {}
        for chunk in chunked(sorted(fallback), 500):
            stored.update((t.tsdb_id, t) for t in SportsTeam.query.filter(SportsTeam.tsdb_id.in_(chunk)))
        self._teams, self._first = {}, defaultdict(set)
        for tid, name in fallback.items():
            team = stored.get(tid)
            full = _full_names(team.full_name if team is not None else name)
            names = set(full)
            # The city _load_teams() guesses for a team not looked up yet, whether or not it has been.
            names |= {' '.join(n.split()[:-1]) for n in full if len(n.split()) > 1}
            if team is not None:
                more = json.loads(team.names or '[]') + json.loads(team.own_names or '[]') + [team.city or '']
                names |= {normalize(s) for n in more if n for s in state_spellings(n)}
            self._teams[tid] = (full, frozenset(n for n in names if n))
            for n in full:
                self._first[n.split()[0]].add(n)
        self._by_league = by_league

    def foreign_to(self, league_id: int) -> frozenset:
        """Every name and city of the teams in other leagues' stored games that are not this league's
        teams too (LeagueText.foreign). A team in two leagues is each one's own: which of the two a
        listing is then goes by the 13-hour window around a stored game, as two games of one pair do."""
        self._load()
        if league_id not in self._foreign:
            mine = self._by_league.get(league_id, set())
            self._foreign[league_id] = frozenset(n for tid, (_, names) in self._teams.items() if tid not in mine
                                                 for n in names)
        return self._foreign[league_id]

    def _names_two(self, text: str) -> bool:
        """The normalized text holds two full names of any followed league's teams: the cheap test
        that decides which rows are fetched at all."""
        found = {n for w in set(text.split()) for n in self._first.get(w, ()) if _has(text, n)}
        return len(found) >= 2

    def rows(self, lo: datetime, hi: datetime) -> list:
        """[Row] starting in [lo, hi) whose title or sub-title holds a joiner and two full names."""
        if self._rows is None or lo < self._lo:
            self._fetch(min(lo, self.now - LOOKBACK - WINDOW))
        return [r for r in self._rows if lo <= r.start < hi]

    def _fetch(self, lo: datetime):
        self._load()
        m = self.model
        likes = [c for p in _JOINER_LIKES for c in (m.title.like(p), m.sub_title.like(p))]
        # A source's read is bounded by stop_time as source_games()' own is: with no channel named,
        # the guide's source index bounded by it reads the least. A row starting at or after `lo`
        # stops after it, so the bound drops nothing.
        bound = (m.stop_time > lo,) if self.scope else ()
        ids = []
        for title, sub_title, found in (db.session.query(m.title, m.sub_title, db.func.group_concat(m.id))
                                        .filter(m.start_time >= lo, or_(*likes), *self.scope, *bound)
                                        .group_by(m.title, m.sub_title)):
            if self._names_two(normalize(f'{title} {sub_title or ""}')):
                ids += [int(i) for i in found.split(',')]
        self._rows = [r for chunk in chunked(sorted(ids), 500) for r in _rows(m, (m.id.in_(chunk), *self.scope))]
        self._lo = lo

    def channels(self) -> list:
        """[NamedChannel] whose name holds a joiner and two full names, read as _candidate_names()
        reads a league's."""
        if self._channels is None:
            from .database import ProviderLineupEntry
            self._load()
            self._channels = _named_channels(or_(*[Channel.name.like(p) for p in _JOINER_LIKES]),
                                             or_(*[ProviderLineupEntry.name.like(p) for p in _JOINER_LIKES]),
                                             self.now, keep=self._names_two)
        return self._channels


#: Words that make a full name another club's when they stand beside it: `Ironvale Bears FC`,
#: `Ironvale Bears II` and `Ironvale Bears Women` are not the Ironvale Bears (dev/changelog/2083).
_CLUB_WORDS = frozenset(('fc', 'sc', 'cf', 'afc', 'ac', 'cd', 'ud', 'sv', 'fk', 'sk', 'bk', 'united',
                         'city', 'ii', 'iii', 'women', 'womens', 'reserves', 'academy',
                         'u17', 'u18', 'u19', 'u20', 'u21', 'u23'))


def _full_in(text: str, team: TeamText, lt: LeagueText) -> bool:
    """The normalized text names the team by a full name no other league's team has, standing on its
    own rather than inside a longer name of the league (_standing_spans) or beside a word that makes
    it another club's (_CLUB_WORDS)."""
    names = [n for n in team.full if n not in lt.foreign and _has(text, n)]
    return any(not (set(text[:a].split()[-1:]) | set(text[b:].split()[:1])) & _CLUB_WORDS
               for a, b in (_standing_spans(text, names, lt) if names else ()))


def _pair_named(parts: tuple, text: str, home: TeamText, away: TeamText, lt: LeagueText) -> tuple:
    """('name', 'name') when the row names both teams by a full name (_full_in) and one of `parts` (a
    title, a sub-title, a channel's name) holds the two side by side with only a joiner between
    them, else (None, None). A provider's team channels name their market's teams with nothing
    between them, and so does a show about two teams."""
    if not (_full_in(text, home, lt) and _full_in(text, away, lt)):
        return None, None
    a = TeamText([n for n in home.full if n not in lt.foreign])
    b = TeamText([n for n in away.full if n not in lt.foreign])
    for part in parts:
        if part and _faces_off(_RANKING.sub('', _fold(part)), a, b, lt):
            return 'name', 'name'
    return None, None


def _full_name_index(lt: LeagueText) -> dict:
    """{first word: [(full name, team id)]} for this run's teams' full names that are no other
    league's, so a row is tested only against the names it could hold."""
    out = defaultdict(list)
    for tid, team in lt.teams.items():
        for n in team.full:
            if n not in lt.foreign:
                out[n.split()[0]].append((n, tid))
    return out


def _near_start(when: datetime, event) -> bool:
    """Within DISAGREE of the game's start, TheSportsDB's or the one the guide gave it."""
    return any(s is not None and abs(when - s) <= DISAGREE for s in (event.start_at, event.guide_start))


def _pair_fits(lt: LeagueText, row, event, now: datetime) -> bool:
    """A listing naming its game by the two teams alone names no other day in its title or sub-title
    (a stale event slot's `St. Louis Blues vs Pittsburgh Penguins ... @ Nov 19 3:30 PM :Disney+ USA 64`
    sat on the Blues' Dec 2 game), and in a league of schools starts within DISAGREE of the game's
    start: a school's name is every sport's it plays, and the hour is what tells its football game
    from its basketball game (dev/changelog/2083)."""
    for part in (row.title, row.sub_title):
        day = event_names.read(part, now).clock.day if part else None
        if day is not None and abs(day - _event_day(event)) > NAME_DAY_SLACK:
            return False
    return not lt.schools or _near_start(row.start, event)


#: How much of a description is read: its opening sentence is all _opening_teams() looks at.
OPENING_CHARS = 240
#: `The Detroit Lions host the Tampa Bay Buccaneers in NFL regular-season play at Ford Field.` The
#: first team is at most six words inside the first sentence, with no comma or semicolon, so `The
#: NBA's biggest stars, jaw-dropping plays ...` is not a game; the second ends where the venue, city,
#: week, date or sentence begins, so a city after it is never read as a team. Neither `St. Louis` nor
#: an initial (`Stephen F. Austin`, `N.C. State`) ends a sentence (dev/changelog/1680, 1681).
_OPENING = re.compile(
    r"^The\s+(?P<a>(?:[^,;:!?.]|(?<=\bSt)\.|(?<=\bMt)\.|(?<=\bFt)\.|(?<=\b[A-Z])\.)+?)\s+"
    r"(?:hosts?|visits?|faces?|meets?|takes?\s+on|plays?)\s+(?:the\s+)?"
    r"(?P<b>[^,;:!?]+?)"
    r"(?=\s+(?:in|at|during|for|on|from)\s|[,;:!?]|(?<!\bSt)(?<!\bMt)(?<!\bFt)(?<!\b[A-Z])\.(?:\s|$)|\s*$)", re.IGNORECASE)
#: `No. 12` before a team, and `(8-2, 5-2 SEC)` after one, stand between the verb and the team. Only an
#: aside holding a digit is a record: `Miami (Ohio)` is the school's name (dev/changelog/1662).
_OPENING_RANKING = re.compile(r'\bNo\.?\s*\d+\s*', re.IGNORECASE)
_OPENING_ASIDE = re.compile(r'\([^)]*\d[^)]*\)')
_OPENING_MAX_WORDS = 6
#: A description whose first line is the matchup, `Washington Capitals at Seattle Kraken`, with the
#: sentence about it on the next line: every NHL team channel's listing on one of prod's accounts on
#: 2026-12-11, under the title `NHL Hockey` (dev/changelog/1991). The line may end in a venue and a
#: period (`New York Knicks at Charlotte Hornets from Spectrum Center.`, `San Jose Sharks v Los
#: Angeles Kings.`); each side must then be one of the two teams' names exactly (_teams_in_opening).
_OPENING_LINE = re.compile(r'^\s*(?P<a>[^,;:!?@]+?)\s+(?:at|@|vs\.?|v\.?)\s+(?P<b>[^,;:!?@]+?)'
                           r'(?:\s+(?:from|at)\s+[^,;:!?@]+?)?\.?\s*$', re.IGNORECASE)
#: How a description named the game, as a match's reason says it (_judge_matchup).
OPENING_SENTENCE = 'sentence'
OPENING_LINE = 'line'
OPENING_WORDS = {OPENING_SENTENCE: "in its description's first sentence", OPENING_LINE: "in its description's first line"}
#: A hit's `described` when the listing names no team and names the game's bowl (_bowl_games).
NAMED_BY_BOWL = 'bowl'


def _flat(text: str) -> str:
    return ' '.join(_OPENING_ASIDE.sub(' ', _OPENING_RANKING.sub(' ', text)).split())


def _opening_teams(lt: LeagueText, row) -> tuple | None:
    """(first team's text, second team's text, how), the two normalized, from the description's
    opening clause (`how` OPENING_SENTENCE) or from a first line that is the matchup alone
    (OPENING_LINE), or None. Read only for a row whose title or sub-title names the league in its
    text and names no team or city of it: on two of prod's accounts every local station's game was
    named only there (DESIGN-sports-data.md 6.7). Every wide false match in the investigation came
    from reading the whole description, so nothing past the opening clause or the first line is
    read, the league is never taken from it, and a tied category alone is not enough (the same
    sentence opens a film's description)."""
    if not row.opening or lt.evidence(row.text, None) != 'text':
        return None
    if any(_has(row.text, n) for n in lt.every_name) or any(
            t.city and _has(row.text, t.city) for t in lt.teams.values()):
        return None
    m = _OPENING.match(_flat(row.opening))
    if m is not None and len(m['a'].split()) <= _OPENING_MAX_WORDS:
        a, b = normalize(m['a']), normalize(' '.join(m['b'].split()[:_OPENING_MAX_WORDS]))
        return (a, b, OPENING_SENTENCE) if a and b else None
    m = _OPENING_LINE.match(_flat(row.opening.split('\n', 1)[0]))
    if m is None or max(len(m['a'].split()), len(m['b'].split())) > _OPENING_MAX_WORDS:
        return None
    a, b = normalize(m['a']), normalize(m['b'])
    return (a, b, OPENING_LINE) if a and b else None


def _teams_in_opening(opening: tuple, home: TeamText, away: TeamText, lt: LeagueText) -> tuple:
    """(how home is named, how away is named) when the opening clause's or line's two teams are these
    two, in either order (a sentence puts the home team first, but not always, and a line puts it
    second), else (None, None). A sentence's side names its team among other words (`the No. 5
    Ironvale Bears`); a line's side is the team's name or its city and nothing else, so a line saying
    more than the game is not read as one."""
    a, b, how = opening
    if how == OPENING_SENTENCE:
        named = _team_in
    elif how == OPENING_LINE:
        named = _team_alone
    else:
        raise ValueError(f'unknown opening form {how!r}')
    for first, second in ((a, b), (b, a)):
        got_home, got_away = named(first, home, lt), named(second, away, lt)
        if got_home is not None and got_away is not None:
            return got_home, got_away
    return None, None


def _team_alone(text: str, team: TeamText, _lt: LeagueText) -> str | None:
    """'name' or 'city' when the normalized `text` is exactly one of the team's names or its city."""
    if text in team.names:
        return 'name'
    return 'city' if team.city and text == team.city else None


def _marked_live(title: str | None) -> bool:
    """A live mark read before strip_marks takes it off (6.2): the `ᴸᶦᵛᵉ` suffix or a `Live:` prefix."""
    raw = title or ''
    return 'ᴸᶦᵛᵉ' in raw or raw.lstrip().lower().startswith('live:')


# ---------------------------------------------------------------------------
# Matchups (6.3)
# ---------------------------------------------------------------------------

@dataclass
class Found:
    row: Row
    strength: str
    reason: str
    airing: str = SPORTS_AIRING_UNKNOWN
    #: Kept by _airing: the strong rows decide what a group's first airing is.
    evidence: str = ''
    #: A person marked it a wrong match: still stored, so it is never marked gone, but it takes no
    #: part in the guide's start, the first airing or the trust measurement.
    rejected: bool = False


#: A ranking in front of a team, `#7 BYU vs. #23 Baylor`, which would otherwise stand between the joiner
#: and the team.
_RANKING = re.compile(r'#\s*\d+\s*')
_HOME_SECOND = frozenset(('at', '@'))


def _named_pair(parts: tuple, teams: dict):
    """(first team id, second team id, joiner) for a title or episode name that names exactly two of
    the league's teams by name with only a joiner between them, else None. A team named only inside
    another's longer name is not named: `Florida Atlantic at Tulsa` names Florida Atlantic, not
    Florida. Cities are never read here, since a lookup by a guessed team costs a call."""
    for part in parts:
        if not part:
            continue
        text = normalize(part)
        named = [tid for tid, team in teams.items() if any(_has(text, n) for n in team.names)]
        if len(named) < 2:
            continue
        folded = _RANKING.sub('', _fold(part))
        spans = {tid: _spans(folded, TeamText(teams[tid].names)) for tid in named}
        every = [(s, tid) for tid, found in spans.items() for s in found]
        kept = {tid for tid, found in spans.items()
                if _uncovered(found, [o for o, other in every if other != tid])}
        if len(kept) != 2:
            continue
        a, b = sorted(kept)
        for first, second in ((a, b), (b, a)):
            for s1 in spans[first]:
                for s2 in spans[second]:
                    if (s1[1] <= s2[0] and _JOINER.fullmatch(folded[s1[1]:s2[0]])
                            and not _HYPHEN_AFTER.match(folded[s2[1]:])):
                        return first, second, folded[s1[1]:s2[0]].strip()
    return None


#: A word hyphened onto the second team's name makes it another team: `Wyoming at Texas-El Paso` is not
#: Texas, and the guide's spelling matches none of TheSportsDB's (UTEP), so no longer name rules it out.
#: The first team needs no such check, since the text between it and the second must be a joiner. Only
#: a hyphen with no space: `Baylor at BYU - Live` is a separator.
_HYPHEN_AFTER = re.compile(r'-\w')


def _names_past_year(text: str, season: str | None) -> bool:
    """A year before the season's first, `2022 Rose Bowl Ohio State vs Utah`: a game long played."""
    first = (season or '')[:4]
    return first.isdecimal() and any(int(y) < int(first) for y in _YEAR.findall(text))


def _unstored_games(lt: LeagueText, rows: list, hits: dict, capped: list, now: datetime) -> list:
    """[(UTC day, home id, away id)] to look up by name: listings where a round answer was cut, with
    the league, of a game not over yet, naming two of its teams side by side, that matched no stored
    game. `Away at Home` gives the order; any other joiner could be either, so both are asked. One
    check per distinct title a day, however many channels list it. A listing that says it is a
    replay, or names an earlier season's year, is a game already played and is never looked up: on
    prod they were asked about on the day they re-aired (dev/docs/BUGS.md 2026-11-14 @ 11:28:49 am)."""
    from .sports_data import lookup_days
    matched = {id(hit[0]) for found in hits.values() for hit in found}
    by_text = {}
    for row in rows:
        if id(row) in matched or row.stop <= now or _not_a_game(lt, row):
            continue
        if not any(lo <= row.start <= hi for lo, hi in capped) or lt.evidence(row.text, row.category) is None:
            continue
        if _RERUN.search(row.text) or _names_past_year(row.text, lt.league.current_season):
            continue
        key = (row.title, row.sub_title, row.start.date())
        if key not in by_text or row.start < by_text[key]:
            by_text[key] = row.start
    out = []
    for (title, sub_title, _day), start in sorted(by_text.items(), key=lambda kv: kv[1]):
        pair = _named_pair((title, sub_title), lt.teams)
        if pair is None:
            continue
        first, second, joiner = pair
        orders = [(second, first)] if joiner in _HOME_SECOND else [(first, second), (second, first)]
        out += [(day, home, away) for home, away in orders for day in lookup_days(start)]
    return list(dict.fromkeys(out))


def _not_a_game(lt: LeagueText, row) -> bool:
    """A listing too short to be a game, or saying a word that rules one out (app/sports_skips.py)."""
    return row.minutes < lt.skips.minutes(sports_skips.LENGTH_GAME) or lt.skips.says(sports_skips.KIND_GAME, row.text)


def _identify_matchups(lt: LeagueText, events: list, rows: list, pair_rows=(), now: datetime = None) -> dict:
    """{event id: [(row, league evidence, home, away, from the description)]}: the rows that are each
    game, before strength. A row with two candidate games of the same pair goes to the nearer (NHL
    home-and-home series). A row whose title and sub-title name no game is read for the
    description's opening clause or first line (_opening_teams). A row naming an earlier season's
    year is a game long played: `NFL Game Re-Airs - 2022: Patriots vs. Vikings` was this season's
    game's first airing on prod (dev/docs/BUGS.md 2026-12-18 @ 07:39:41 AM, the re-air entry).

    `pair_rows` (PairListings.rows()) are read only when they name no league: their league is
    'teams', both teams by full names, and `now` reads a date in them (_pair_fits)."""
    pairs = defaultdict(list)
    for e in events:
        pairs[frozenset((e.home_team_id, e.away_team_id))].append(e)
    out = defaultdict(list)
    by_id = {e.id: e for e in events}
    for row in rows:
        if _not_a_game(lt, row) or _names_past_year(row.text, lt.league.current_season):
            continue
        league = lt.evidence(row.text, row.category)
        if league is None:
            continue
        found = _row_games(lt, pairs, row, lambda home, away: (_team_in(row.text, home, lt), _team_in(row.text, away, lt)))
        described = ''
        if not found:
            opening = _opening_teams(lt, row)
            if opening is not None:
                found = _row_games(lt, pairs, row, lambda home, away: _teams_in_opening(opening, home, away, lt))
                described = opening[2]
        if not found and lt.bowls:
            found, described = _bowl_games(lt, by_id, row), NAMED_BY_BOWL
        for event_id, got_home, got_away in found:
            out[event_id].append((row, league, got_home, got_away, described))
    by_word = _full_name_index(lt) if pair_rows else {}
    for row in pair_rows:
        if (_not_a_game(lt, row) or _names_past_year(row.text, lt.league.current_season)
                or lt.evidence(row.text, row.category) is not None or not lt.pair_may_say(row.text, row.category)):
            continue
        named = {tid for w in set(row.text.split()) for n, tid in by_word.get(w, ()) if _has(row.text, n)}
        if len(named) < 2:
            continue
        parts = (row.title, row.sub_title)
        for event_id, got_home, got_away in _row_games(
                lt, {p: c for p, c in pairs.items() if p <= named}, row,
                lambda home, away: _pair_named(parts, row.text, home, away, lt)):
            if _pair_fits(lt, row, by_id[event_id], now or datetime.utcnow()):
                out[event_id].append((row, 'teams', got_home, got_away, ''))
    return out


def bowl_phrase(name: str | None) -> str:
    """The words a listing must say to name a bowl: the word before `Bowl` and `bowl`, so a guide
    that drops the sponsor still names it (`Union Home Mortgage Gasparilla Bowl` and `Gasparilla
    Bowl` are both `gasparilla bowl`). '' when the name has no word of its own before `bowl`."""
    words = normalize(name or '').split()
    if len(words) < 2 or words[-1] != 'bowl' or len(words[-2]) < 3:
        return ''
    return ' '.join(words[-2:])


def _load_bowls(lt: LeagueText, events: list):
    """lt.bowls for this run's matchups, from the games an outside source ties to them. A phrase two
    games share names neither. One query."""
    from .database import SportsSourceGame
    by_tsdb = {e.tsdb_id: e.id for e in events if e.home_team_id or e.away_team_id}
    if not by_tsdb:
        return
    phrases = defaultdict(set)
    for tsdb_id, name in db.session.query(SportsSourceGame.tsdb_event_id, SportsSourceGame.bowl).filter(
            SportsSourceGame.league_id == lt.league.id, SportsSourceGame.bowl.isnot(None),
            SportsSourceGame.missing_since.is_(None), SportsSourceGame.tsdb_event_id.in_(list(by_tsdb))):
        phrase = bowl_phrase(name)
        if phrase:
            phrases[phrase].add(by_tsdb[tsdb_id])
    lt.bowls = {next(iter(ids)): phrase for phrase, ids in phrases.items() if len(ids) == 1}


#: The event ids a curated playlist writes on its lines: one curator's convention, `teamarr-event-<id>`
#: as the guide id, or a `dsx-event-id` tag. Lines with one id are one game.
_EVENT_GUIDE_ID = re.compile(r'teamarr-event-(\d+)$')
_EVENT_ID_TAG = 'dsx-event-id'


def _load_shared_ids(lt: LeagueText):
    """lt.shared, from the lineups' lines (dev/changelog/2062): `Duke vs. Arizona` in `ESPN+` carries
    the id of a line in `College Basketball`, which the league is tied to. Evidence of the league
    only. An id is ESPN's, so it names no event of ours, and a line from an earlier day keeps its id,
    so the listing's own teams and time decide. A guide id of any other kind is never read: a
    network's is shared by hundreds of lines. One query."""
    from . import provider_lineups
    from .database import ProviderLineupEntry as entry
    tied = {name for name, is_replay in lt.categories.items() if not is_replay}
    if not tied:
        return
    category_of, streams = {}, defaultdict(set)
    for pc, category, guide_id, tags in db.session.execute(
            provider_lineups.listings(entry.provider_channel_id, entry.category, entry.guide_id, entry.tags)
            .where(or_(entry.guide_id.like('teamarr-event-%'), entry.tags.like(f'%"{_EVENT_ID_TAG}"%')))):
        found = _EVENT_GUIDE_ID.match(guide_id or '')
        event_id = found.group(1) if found else _tagged_event_id(tags)
        if not event_id:
            continue
        streams[event_id].add(pc)
        if category in tied:
            category_of[event_id] = min(category, category_of.get(event_id, category))
    lt.shared = {pc: category for event_id, category in sorted(category_of.items()) for pc in streams[event_id]}


def _tagged_event_id(tags: str | None) -> str:
    """The event id in a line's stored tags, '' when it has none that reads."""
    try:
        read = json.loads(tags) if tags else {}
    except ValueError:
        return ''
    value = read.get(_EVENT_ID_TAG) if isinstance(read, dict) else None
    return value.strip() if isinstance(value, str) else ''


def _bowl_games(lt: LeagueText, by_id: dict, row) -> list:
    """[(event id, 'name', 'name')] for a row that names no team and names a game's bowl, within
    OFF_LIMIT of the game: `NCAA Football: Union Home Mortgage Gasparilla Bowl (ESP)`. A bowl's name
    is the game's own, so it counts as both teams by name; the time keeps a replay days later out
    (dev/changelog/2221)."""
    return [(event_id, 'name', 'name') for event_id, phrase in lt.bowls.items()
            if _has(row.text, phrase) and abs(row.start - _anchor(by_id[event_id])) <= OFF_LIMIT]


def _row_games(lt: LeagueText, pairs: dict, row, named) -> list:
    """[(event id, how home is named, how away is named)] for the games whose two teams `named(home,
    away)` finds in the row, each the nearest of its pair inside the window."""
    out = []
    for pair, candidates in pairs.items():
        home_id, away_id = tuple(pair) if len(pair) == 2 else (next(iter(pair)),) * 2
        home, away = lt.teams.get(home_id), lt.teams.get(away_id)
        if home is None or away is None:
            continue
        got_home, got_away = named(home, away)
        if got_home is None or got_away is None:
            continue
        near = [e for e in candidates if abs(row.start - _anchor(e)) <= WINDOW]
        if not near:
            continue
        event = min(near, key=lambda e: abs(row.start - _anchor(e)))
        if event.home_team_id != home_id:
            got_home, got_away = got_away, got_home
        out.append((event.id, got_home, got_away))
    return out


def _anchor(event) -> datetime:
    """TheSportsDB's start, or the middle of its local date when it gave none."""
    if event.start_at is not None:
        return event.start_at
    return datetime.combine(event.local_date, time(12))


def _starts(rows: list) -> tuple:
    """({start: {streams}}, {start: whether it is marked live}). Every count of a start's listings
    is of streams (Row.voter), and a start is marked live when LIVE_SHARE of its streams are."""
    by_start, marked = defaultdict(set), defaultdict(set)
    for row in rows:
        by_start[row.start].add(row.voter)
        if row.is_live:
            marked[row.start].add(row.voter)
    live = defaultdict(bool)
    for start, streams in by_start.items():
        live[start] = bool(marked[start]) and len(marked[start]) >= LIVE_SHARE * len(streams)
    return by_start, live


def _guide_start(rows: list, event) -> tuple:
    """(start, streams): the start the game is given. TheSportsDB's time is what the rest of the app
    relies on, so a start within DISAGREE of it beats any start further off; then one marked live;
    then the most streams (_starts()); then the nearest. 104 NFL Network feeds listing a 12:30 AM
    replay once outvoted the 48 channels carrying the 8:15 PM game live, and every listing of the
    live game was then dropped as too early (dev/changelog/1620). A start further off is used only when none is
    near, and only when it is marked live or on FAR_MIN_CHANNELS: the 12-hour typo case (6.3). With
    no time from TheSportsDB, any start the guide gives is used. (None, 0) when none qualifies.
    For a game TheSportsDB has moved, a start nearer its old time than its new one is not near:
    the guide listing the old time is behind, and any listing of the new time wins
    (dev/changelog/1623)."""
    by_start, live = _starts(rows)
    if not by_start:
        return None, 0
    best, near = _best_start(by_start, live, event, _moved(event))
    if event.start_at is not None and not near and not live[best] and len(by_start[best]) < FAR_MIN_CHANNELS:
        return None, 0
    return best, len(by_start[best])


def _named_strong(league: str, home: str, away: str) -> bool:
    """A hit whose words make a strong match: the league's category, or both teams by name. Its
    time can still make it weak (_judge_matchup)."""
    return league == 'category' or (home == 'name' and away == 'name')


def _voters(hits: list, event, trusted: bool, rejected) -> tuple:
    """(voters, on time): the rows that vote on a game's start, and whether they are listings at
    TheSportsDB's time. The voters are the rows that will come out strong, since only a strong match
    is one Record, a rule, a sports channel or a game's health check takes
    (auto_rules_sports.GameIndex). A strongly named listing within AGREE of TheSportsDB's start, in
    a game TheSportsDB has not moved, checks the game's time: those listings alone vote, and
    _judge_matchup() makes every listing 5 to 90 minutes off weak, but one opening up to EARLY_CARRY
    early and running through the game, which carries it without voting. Chiefs at Rams: a "NFL
    Chiefs @ Rams" block from 7:00 PM on 153 channels, 75 minutes early, outvoted the 8:15 PM listing
    on 72 that Record took (dev/docs/BUGS.md 2026-12-01 @ 06:21:23 AM).

    In a trusted league that holds for any listing at TheSportsDB's time. In a league not trusted it
    holds only when the listings at TheSportsDB's time are at least ON_TIME_MIN_SHARE of the most
    listed other start (_holds_its_own). Without it, nothing made the Chiefs block weak, so it took
    the start and the game disagreeing cost the league more trust, a loop (dev/docs/BUGS.md
    2026-12-01 @ 05:49:38 PM). The floor was chosen when 2 channels at Texans at Steelers' 8:20 PM
    would have made weak the 113 that list it from 8:10; EARLY_CARRY keeps those strong in either
    league, so the floor decides only the start there. With no listing at TheSportsDB's time the strongly named
    rows vote, so a guide that lists every game late still moves the start and the league's trust.
    Empty when no row is strongly named: the caller then counts every row, as a race does."""
    named = [h[0] for h in hits if _anchor_key(event.id, h[0]) not in rejected and _named_strong(*h[1:4])]
    if event.start_at is not None and not _moved(event):
        on_time = [r for r in named if abs(r.start - event.start_at) <= AGREE]
        if on_time and (trusted or _holds_its_own(on_time, named, event)):
            return on_time, True
    return named, False


def _holds_its_own(on_time: list, named: list, event) -> bool:
    """The streams listing a game at TheSportsDB's time are at least ON_TIME_MIN_SHARE of those at
    the most listed other start within DISAGREE of it."""
    others = defaultdict(set)
    for r in named:
        if AGREE < abs(r.start - event.start_at) <= DISAGREE:
            others[r.start].add(r.voter)
    most = max((len(ids) for ids in others.values()), default=0)
    return len({r.voter for r in on_time}) >= ON_TIME_MIN_SHARE * most


def _best_start(by_start: dict, live: dict, event, moved: bool) -> tuple:
    """(start, whether it is near TheSportsDB's): the ranking games and races share. A start within
    DISAGREE of TheSportsDB's beats any further off, then one marked live, then the most streams,
    then the nearest. With `moved`, a start nearer TheSportsDB's previous time than its new one is
    not near (dev/changelog/1623)."""
    anchor, timed = _anchor(event), event.start_at is not None

    def near(s):
        if moved and abs(s - event.previous_start) < abs(s - event.start_at):
            return False
        return timed and abs(s - event.start_at) <= DISAGREE
    best = max(by_start, key=lambda s: (near(s), live[s], len(by_start[s]), -abs((s - anchor).total_seconds())))
    return best, near(best)


def _moved(event) -> bool:
    """TheSportsDB has moved this game's start by more than AGREE."""
    return (event.start_at is not None and event.previous_start is not None
            and abs(event.start_at - event.previous_start) > AGREE)


def _behind_start(event, computed):
    """`computed` when it is the guide still listing TheSportsDB's previous start for a game it has
    moved, else None (dev/changelog/1623). TheSportsDB's time is the one this app relies on, so
    its move wins over a guide that has not caught up."""
    if computed is None or not _moved(event):
        return None
    off_old, off_new = abs(computed - event.previous_start), abs(computed - event.start_at)
    return computed if off_old <= BEHIND_NEAR and off_old < off_new else None


def _start_settled(event, now: datetime) -> bool:
    """A guide start that has already aired is kept rather than measured again: an import drops
    listings that have aired, so the rows left an hour after a night game are its replays, and
    reading the start from them would call the game's time wrong and spend the league's trust.
    TheSportsDB's start has to have aired too: a stored start hours before it is measured again
    until then, so a placeholder's start that has passed cannot stand in for a game still to come
    (dev/changelog/1620)."""
    aired = event.guide_start is not None and event.guide_start + OFF_LIMIT < now
    return aired and (event.start_at is None or event.start_at + OFF_LIMIT < now)


def kept_start(event) -> bool:
    """The game had started by the start it was given when TheSportsDB moved it, so it keeps that
    start: a move during a game (a rain delay entered at the restart) never marks the guide behind
    or moves its listings, which would put the sports channels' waiting screen over a game on the
    air (dev/changelog/1626). `start_changed_at` is when the move was read and `guide_start` the
    start in use until then; one more than OFF_LIMIT from TheSportsDB's old start is not taken as
    the game having started, so a placeholder's passed start cannot hold a game still to come
    (dev/changelog/1620). The matcher holds matchups and races by it (races since dev/changelog/1632);
    the trust count leaves out any event it is true of. `previous_start` stays the start the game had
    before its first move once it is true (sports_data._store_parsed), so a delay entered in steps
    stays held, and sports_times.running_late() is the whole delay. A move further than MAX_DELAY
    from the start the game began at is a new date, not a delay (a race rained out to Monday, a
    suspended game resumed next week), so it is not held: its window is not stretched a day, and its
    listings are found again near the new time."""
    return (event.guide_start is not None and event.start_changed_at is not None
            and event.previous_start is not None and event.guide_start <= event.start_changed_at
            and abs(event.guide_start - event.previous_start) <= OFF_LIMIT
            and (event.start_at is None or abs(event.start_at - event.guide_start) <= MAX_DELAY))


def _settled_start(event, computed, channels: int, now: datetime) -> tuple:
    if _start_settled(event, now):
        return event.guide_start, event.guide_channels or 0
    return computed, channels


def _anchor_key(event_id: int, row) -> tuple:
    return event_id, row.voter, row.start, title_key(row.title)


def _judge_matchup(event, lt: LeagueText, hits: list, trusted: bool, now: datetime, clock, rejected=frozenset()) -> tuple:
    """([Found], guide start, channels, behind) for one game. `clock` writes a time for a reason
    sentence; `rejected` holds the anchors a person marked a wrong match, which are left out of the
    guide's start. `behind` is the start the guide still lists for a game TheSportsDB has moved, and
    the guide start given is then TheSportsDB's (_behind_start). A game that had started when
    TheSportsDB moved it keeps the start it had (kept_start), and its listings are judged from that
    start rather than the moved one."""
    counted_rows = [h[0] for h in hits if _anchor_key(event.id, h[0]) not in rejected]
    voters, on_time = _voters(hits, event, trusted, rejected)
    held = kept_start(event)
    kept = held or _start_settled(event, now)
    if kept:
        guide_start, guide_channels, behind = event.guide_start, event.guide_channels or 0, event.guide_behind_start
    else:
        guide_start, guide_channels = _guide_start(voters or counted_rows, event)
        behind = _behind_start(event, guide_start)
    # The start the listings themselves give, which judges early rows and airings.
    listed = behind or guide_start
    disagrees = (not held and behind is None and event.start_at is not None and guide_start is not None
                 and abs(guide_start - event.start_at) > DISAGREE)
    ref = listed if (held or behind or disagrees or event.start_at is None) else event.start_at
    # A listing at TheSportsDB's time checks this game's time even in a league not trusted (_voters).
    checked = (trusted or on_time) and not held and behind is None and not disagrees and event.start_at is not None
    by_start, _live = _starts(counted_rows)
    # Every listing at the game's start, whatever its strength, is what an early start is weighed
    # against; guide_channels counts the voters only. A kept start's listings may have aired out of
    # the guide, so its stored count stands in when it is the larger.
    at_start = len(by_start.get(listed, ()))
    if kept:
        at_start = max(at_start, guide_channels)
    # An early listing carries the game only if what is left of it from the start would be a game
    # listing by itself (EARLY_CARRY): a 90-minute slot opening 30 minutes early is the hour before
    # the next slot, not the game's channel opening early.
    game_length = timedelta(minutes=lt.skips.minutes(sports_skips.LENGTH_GAME))
    found = []
    for row, league, home, away, described in hits:
        delta = row.start - ref
        # An early row is a placeholder unless more channels list its start than list the game's:
        # 397 FOX stations at 3:30 PM against 44 at TheSportsDB's 7:00 PM are not one channel's slate
        # repeated every 2 hours, and whichever is the game, it stays matched (dev/changelog/1620).
        if delta < -EARLY_LIMIT and (listed is None or len(by_start[row.start]) <= at_start):
            continue
        names = home == 'name' and away == 'name'
        if _named_strong(league, home, away):
            strength = SPORTS_MATCH_STRONG
            evidence = 'both teams by name' if names else 'both teams'
        else:
            strength = SPORTS_MATCH_WEAK
            evidence = 'the teams by city' if home == away == 'city' else 'one team by name and one by city'
        if described == NAMED_BY_BOWL:
            evidence = 'the bowl by name, which ESPN gives for this game'
        elif described:
            evidence += ' ' + OPENING_WORDS[described]
        if league == 'teams':
            evidence = 'named side by side'
        if league == 'text':
            where = 'the league named in the listing'
        elif league == 'category':
            where = (f'the event id its lineup gives it, which a channel in {row.category} shares' if row.by_id
                     else f'its category, {row.category}')
        elif league == 'teams':
            where = 'its two teams, whose full names no other league has'
        else:
            raise ValueError(f'league evidence nothing handles: {league!r}')
        if checked and AGREE < abs(delta) <= OFF_LIMIT:
            if delta < timedelta(0) and -delta <= EARLY_CARRY:
                past = row.stop - ref
                when = f'starting {_minutes(-delta)} early and '
                if past >= game_length:
                    when += f'running {_minutes(past)} past the listed time'
                else:
                    strength = SPORTS_MATCH_WEAK
                    when += ('ending before the listed time' if past <= timedelta(0) else
                             f'running only {_minutes(past)} past the listed time, short of a full listing')
            else:
                strength = SPORTS_MATCH_WEAK
                when = f'starting {_minutes(abs(delta))} {"early" if delta < timedelta(0) else "late"}'
        elif checked:
            when = 'at the listed time' if abs(delta) <= AGREE else 'later the same day'
        elif held:
            when = (f'near {clock(listed)}, where the guide lists it. It had started at {clock(guide_start)} '
                    f'when TheSportsDB moved it to {clock(event.start_at)}, and one that has started keeps '
                    f'its start')
        elif behind:
            when = (f'near {clock(behind)}, where the guide still lists it. TheSportsDB moved it from '
                    f'{clock(event.previous_start)} to {clock(event.start_at)}, and that is the time used')
        elif disagrees:
            when = (f'at {clock(guide_start)}, the time the guide lists. TheSportsDB lists '
                    f'{clock(event.start_at)}')
        else:
            when = "near the listed time, which is not checked for this league yet"
        found.append(Found(row, strength, f'Matched on {where}, {evidence}, {when}.', evidence=evidence,
                           rejected=_anchor_key(event.id, row) in rejected))
    _airing(found, lt, ref, checked, floor=listed)
    # A kept start is returned as stored: one TheSportsDB moves after the game began stays put.
    return found, (event.start_at if behind and not kept else guide_start), guide_channels, behind


def _minutes(delta: timedelta) -> str:
    return counted(int(delta.total_seconds() // 60), 'minute')


def _airing(found: list, lt: LeagueText, ref: datetime, checked: bool, floor: datetime = None):
    """first, replay or unknown (6.5). Doubt is unknown, and unknown is never skipped. With a time
    that can be believed, a row more than 90 minutes after it is a replay. Without one, the earliest
    strong row of each title and episode is the first airing, and so is a row marked live or within
    90 minutes of it. `floor` is the event's guide start, so once the live rows have aired out of
    the guide its replays are still measured from the game, not from each other."""
    groups = defaultdict(list)
    for f in found:
        groups[f.row.keys].append(f)
    for group in groups.values():
        strong = [f.row.start for f in group if f.strength == SPORTS_MATCH_STRONG and not f.rejected]
        earliest = min(strong + ([floor] if floor and strong else [])) if strong else None
        for f in group:
            if lt.categories.get(f.row.category):
                f.airing = SPORTS_AIRING_REPLAY
            elif checked:
                f.airing = SPORTS_AIRING_REPLAY if f.row.start - ref > OFF_LIMIT else SPORTS_AIRING_FIRST
            elif earliest is None:
                f.airing = SPORTS_AIRING_UNKNOWN
            elif (f.row.is_live or f.row.start - earliest <= OFF_LIMIT
                  or (floor is not None and abs(f.row.start - floor) <= OFF_LIMIT)):
                # The start the game is given is its first airing even when more channels list an
                # earlier one (dev/changelog/1620).
                f.airing = SPORTS_AIRING_FIRST
            else:
                f.airing = SPORTS_AIRING_REPLAY


# ---------------------------------------------------------------------------
# Field events (6.4)
# ---------------------------------------------------------------------------

def _band(event) -> tuple:
    day = datetime.combine(event.local_date, time())
    return day - BAND_MARGIN, day + timedelta(days=1) + BAND_MARGIN


def _race_words(text: str, lt: LeagueText) -> set:
    """The words of a race's name or listing that say which race it is. The season's own year says
    nothing (`2026 Supercars Championship` on race day, dev/changelog/1766); another year does."""
    for term in lt.terms:
        text = f' {text} '.replace(f' {term} ', ' ')
    season = set(normalize(lt.league.current_season).split()) if lt.league.current_season else set()
    return {s for w in text.split() if w not in _RACE_FILLER and w not in season
            for s in _RACE_SPELLINGS.get(w, (w,))}


def _session_words(text: str, lt: LeagueText) -> set:
    """_race_words() less the session's own words and numbers, which are compared on their own: what
    is left says which race weekend it is."""
    return {w for w in _race_words(text, lt) if w not in _SESSION_FILLER and not _SESSION_TOKEN.match(w)
            and not (lt.league.sport in sports_words.RACE_SPORTS and _SHORT_PRACTICE.fullmatch(w))}


def _nearest_alone(events: list, start: datetime):
    """The one event whose TheSportsDB start is within OFF_LIMIT of `start`, or None when none or
    more than one is."""
    near = [e for e in events if e.start_at is not None and abs(e.start_at - start) <= OFF_LIMIT]
    return near[0] if len(near) == 1 else None


def _race_number(text: str) -> int | None:
    """The race a normalized name numbers, `Race 35`, or None."""
    found = _RACE_NUMBER.search(text)
    return int(found.group(1)) if found else None


def _weekends(league_id: int, fields: list) -> dict:
    """{(season, round): the round's races by start} for the rounds of `fields`, read whole: a run's
    events start 15 hours back (LOOKBACK), so by a weekend's last race its first is no longer among
    them, and counting the races in hand would make `Race 2` the wrong one. One query."""
    rounds = {(e.season, e.round) for e in fields if e.round is not None}
    if not rounds:
        return {}
    found = SportsEvent.query.filter(
        SportsEvent.league_id == league_id, SportsEvent.round.in_({r for _s, r in rounds}),
        SportsEvent.start_at.isnot(None)).all()
    out = {}
    for e in sorted(found, key=lambda e: e.start_at):
        if (e.season, e.round) in rounds and event_session(e).kind == SESSION_RACE:
            out.setdefault((e.season, e.round), []).append(e)
    return out


def _weekend_race(row, said: int, words: set, lt: LeagueText, in_band: list, weekends: dict):
    """(event, strength, why) for a listing that numbers a race no race in its band has: the number
    may count the races of the weekend, as `Adelaide Grand Final - Race 3` does for Race 37
    (dev/changelog/1766). It is that race of the round when the listing is on the air at the race's
    start, or names the weekend: a replay of the season's Race 3 at another time and naming another
    place stays unmatched. None otherwise."""
    rounds = {(e.season, e.round) for e in in_band if e.round is not None}
    if len(rounds) != 1:
        return None
    races = weekends.get(rounds.pop(), [])
    if not 1 <= said <= len(races) or races[said - 1].id not in {e.id for e in in_band}:
        return None
    event = races[said - 1]
    rest = words - {str(said)}
    names_weekend = rest <= _race_words(normalize(event.name), lt)
    on_air = row.start <= event.start_at < row.stop
    why = f'Matched on the series and the date, and the listing names race {said} of the weekend, which is {event.name}.'
    if names_weekend and (rest or on_air):
        return event, SPORTS_MATCH_STRONG, why
    if on_air:
        return (event, SPORTS_MATCH_WEAK,
                f'{why[:-1]}, but the guide calls it "{strip_marks(row.sub_title or row.title)}".')
    return None


def _race_hit(row, lt: LeagueText, events: list, kinds: dict, weekends: dict):
    """(event, strength, why) for a listing that names no session, or None. Only a race is ever its
    event. One that does not name the race in full is matched by the race's number when it gives one
    (`Supercars: Race 35`), and never to a race with another number, except a number that counts the
    weekend's races (_weekend_race()). One that gives neither is matched
    when the race is the one event of any kind in its band: `Formula 1` on qualifying day is as likely
    the qualifying, and a race-day replay of another race is not a practice's (dev/changelog/1633).
    On a weekend of races on consecutive days every race-time listing sits in several races' bands,
    so there it goes to the race whose start is nearest it, within OFF_LIMIT and alone, and only one
    still on the air when that race starts: the grid show before it names the weekend too
    (dev/changelog/1712)."""
    banded = [e for e in events if _band(e)[0] <= row.start < _band(e)[1]]
    in_band = [e for e in banded if kinds[e.id].kind == SESSION_RACE]
    if not in_band:
        return None
    words = _race_words(row.text, lt)
    agreeing = [e for e in in_band if (core := _race_words(normalize(e.name), lt)) and core <= words]
    if agreeing:
        event = min(agreeing, key=lambda e: abs(row.start - _anchor(e)))
        return event, SPORTS_MATCH_STRONG, 'Matched on the series and the date, and the listing names this race.'
    said = _race_number(row.text)
    numbered = {e.id: n for e in in_band if (n := _race_number(normalize(e.name))) is not None}
    if said is not None and numbered:
        named = [e for e in in_band if numbered.get(e.id) == said]
        if not named:
            return _weekend_race(row, said, words, lt, in_band, weekends)
        if len(named) != 1:
            return None
        return (named[0], SPORTS_MATCH_STRONG,
                f'Matched on the series and the date, and the listing names race {said}.')
    if len(banded) == 1:
        event = in_band[0]
        if not words:
            return (event, SPORTS_MATCH_STRONG,
                    'Matched on the series and the date. The listing names no race, and this is the only one that day.')
        if words <= _race_words(normalize(event.name), lt):
            return (event, SPORTS_MATCH_STRONG,
                    'Matched on the series and the date. The listing shortens the name of this race, the only '
                    'one that day.')
        return (event, SPORTS_MATCH_WEAK,
                f'Matched on the series and the date, but the guide calls it "{strip_marks(row.sub_title or row.title)}" '
                f'and TheSportsDB calls it "{event.name}".')
    event = _nearest_alone(in_band, row.start)
    if event is None or not row.start <= event.start_at < row.stop:
        return None
    off = abs(event.start_at - row.start)
    when = f'{_minutes(off)} from it' if off else 'at the same time'
    if words <= _race_words(normalize(event.name), lt):
        return (event, SPORTS_MATCH_STRONG,
                f'Matched on the series and the date. The listing does not say which race, and this is the '
                f'race starting nearest it, {when}.')
    return (event, SPORTS_MATCH_WEAK,
            f'Matched on the series and the race starting nearest it, {when}, but the guide calls it '
            f'"{strip_marks(row.sub_title or row.title)}" and TheSportsDB calls it "{event.name}".')


def _session_hit(row, said: Session, lt: LeagueText, events: list, kinds: dict):
    """(event, strength, why) for a listing that names a session, or None. Only a session of the
    kind it names, and of its number when both give one, is ever its event: `Las Vegas F1 GP:
    Practice 2` is never Practice 1 and never the race. A weekend can hold several of one kind in
    a day's band (Supercars' three qualifyings at Adelaide), so a listing that leaves more than one
    open goes to the one whose start is within OFF_LIMIT of it, when only one is."""
    in_band = [e for e in events if kinds[e.id].kind == said.kind and _band(e)[0] <= row.start < _band(e)[1]
               and (said.number is None or kinds[e.id].number in (None, said.number))]
    if not in_band:
        return None
    label = SESSION_LABELS[said.kind]
    words = _session_words(row.text, lt)
    agreeing = [e for e in in_band if (core := _session_words(normalize(e.name), lt)) and core <= words]
    if not agreeing and words:
        # A listing that shortens the weekend's name: `Las Vegas Practice 2` for the Las Vegas
        # Grand Prix's. Only when no event is named in full.
        agreeing = [e for e in in_band if words <= _session_words(normalize(e.name), lt)]
    pool = agreeing or in_band
    event = pool[0] if len(pool) == 1 else _nearest_alone(pool, row.start)
    if event is None:
        return None
    which = 'the only one of the series that day' if len(pool) == 1 else 'the one starting nearest it'
    if agreeing:
        return (event, SPORTS_MATCH_STRONG,
                f'Matched on the series, the date and the {label}, and the listing names this race weekend.')
    if not words:
        return (event, SPORTS_MATCH_STRONG,
                f'Matched on the series, the date and the {label}. The listing names no race, and this {label} '
                f'is {which}.')
    if len(in_band) != 1:
        return None
    return (event, SPORTS_MATCH_WEAK,
            f'Matched on the series, the date and the {label}, but the guide calls it '
            f'"{strip_marks(row.sub_title or row.title)}" and TheSportsDB calls it "{event.name}".')


def _race_start(items: list, event) -> tuple:
    """(start, streams) a race is given, from its strong listings when it has any: a weak one is
    another series on the same day as often as this race, and an F1 Academy listing at 6:00 PM ET
    once set the Las Vegas Grand Prix's start five hours early and made replays of the 82 channels
    carrying it replays (dev/changelog/1627). They are ranked as a game's are (_best_start), except
    that a race always gets a start, however far off, and TheSportsDB's previous time is not read:
    the guide-behind rule of dev/changelog/1623 is for matchups only."""
    pool = [r for r, strength, _ in items if strength == SPORTS_MATCH_STRONG] or [r for r, _, _ in items]
    by_start, live = _starts(pool)
    best, _near = _best_start(by_start, live, event, moved=False)
    return best, len(by_start[best])


#: Two listings of one channel this close together are back to back.
_SPLIT_GAP = timedelta(minutes=1)
#: The longest first piece that is a split and not a show of its own before the race: Adelaide's was
#: 15 minutes. A longer pre-race block under the series' title stays its own listing, so the race
#: after it keeps the start it has always matched at.
_SPLIT_PIECE_MAX = timedelta(minutes=30)


def _join_split(rows: list, lt: LeagueText, short: bool) -> list:
    """`rows` with a listing a guide split in two read as one: a listing too short to be a race (or
    the session it names), directly followed on the same stream by one with the same title and
    sub-title that is long enough by itself, is the start of that one. 49 channels listed Adelaide's
    Race 35 as `Supercars Championship` 05:45-06:00 and again 06:00-07:00: the first was under the
    race length floor and the second started after the race, so neither matched (dev/docs/BUGS.md
    2026-12-23, dev/changelog/2225). One short piece and one full one, never a chain: a channel that
    fills its day with half-hour blocks under one title is not listing a race. A race followed by
    its replay under the same title stays two listings, since the race is long enough by itself.
    The joined row keeps the short piece's start, which is the listing a match is stored on, and the
    full piece's end."""
    by_key = defaultdict(list)
    for r in rows:
        by_key[(r.voter, r.keys, r.start)].append(r)

    def floor(row):
        kind = session_of(row.text, short=short).kind
        return lt.skips.minutes(sports_skips.LENGTH_RACE if kind == SESSION_RACE else sports_skips.LENGTH_SESSION)

    joined, used = [], set()
    for row in sorted(rows, key=lambda r: r.start):
        if id(row) in used:
            continue
        need = floor(row)
        if row.minutes < need and row.stop - row.start <= _SPLIT_PIECE_MAX:
            # Unique by the list's length: two rows of one stream with one title at one start
            # give nothing to key a join on.
            after = [by_key.get((row.voter, row.keys, row.stop + gap)) or [] for gap in (timedelta(0), _SPLIT_GAP)]
            nxt = next((found[0] for found in after if len(found) == 1), None)
            if nxt is not None and nxt is not row and id(nxt) not in used and nxt.minutes >= need:
                used.add(id(nxt))
                row = Row(row.channel_id, row.category, row.title, row.sub_title, row.start, nxt.stop,
                          row.is_live or nxt.is_live, row.text, row.opening, row.stream)
        joined.append(row)
    return joined


def _judge_field_events(lt: LeagueText, events: list, rows: list, trusted: bool, now: datetime,
                        weekends: dict, rejected=frozenset()) -> dict:
    """{event id: ([Found], guide start, channels)} for a league's races and their sessions. A
    listing that names a session (practice, qualifying, a shootout, a sprint) is only ever a listing
    of that session, and one that names none only ever of a race: a race-day replay once landed on
    the practice that was the only event on its day, 84 weak matches on prod (dev/changelog/1633)."""
    kinds = {e.id: event_session(e) for e in events}
    short = lt.league.sport in sports_words.RACE_SPORTS
    hits = defaultdict(list)
    for row in _join_split(rows, lt, short):
        if lt.skips.says(sports_skips.KIND_RACE, row.text):
            continue
        said = session_of(row.text, short=short)
        if said.kind == SESSION_RACE:
            if row.minutes < lt.skips.minutes(sports_skips.LENGTH_RACE) or lt.evidence(row.text, row.category) is None:
                continue
            hit = _race_hit(row, lt, events, kinds, weekends)
        elif said.kind in SESSIONS:
            if row.minutes < lt.skips.minutes(sports_skips.LENGTH_SESSION) or lt.evidence(row.text, row.category) is None:
                continue
            hit = _session_hit(row, said, lt, events, kinds)
        else:
            raise ValueError(f'unknown session kind {said.kind!r}')
        if hit is not None:
            event, strength, why = hit
            hits[event.id].append((row, strength, why))
    out = {}
    by_id = {e.id: e for e in events}
    for event_id, items in hits.items():
        event = by_id[event_id]
        counted_items = [i for i in items if _anchor_key(event_id, i[0]) not in rejected] or items
        # A race TheSportsDB moved after it had started keeps its start, as a game does: a rain delay
        # moved to the green flag otherwise handed the start to whichever listing was nearer the new
        # time, a re-air, and the race on the air became its replay (dev/changelog/1632).
        held = kept_start(event)
        if held:
            earliest, channels = event.guide_start, event.guide_channels or 0
        else:
            seen, seen_channels = _race_start(counted_items, event)
            earliest, channels = _settled_start(event, seen, seen_channels, now)
        found = [Found(r, s, why, rejected=_anchor_key(event_id, r) in rejected)
                 for r, s, why in items if r.start - earliest <= WINDOW]
        disagrees = event.start_at is not None and abs(earliest - event.start_at) > DISAGREE
        checked = trusted and not held and not disagrees and event.start_at is not None
        _airing(found, lt, event.start_at if checked else earliest, checked, floor=earliest)
        out[event_id] = (found, earliest, channels)
    return out


# ---------------------------------------------------------------------------
# Event channels: a channel with no real guide listing at a game's time, whose name is the only one (6.8)
# ---------------------------------------------------------------------------

#: How far ahead a name may name a game. On a Wednesday night one account already named all of
#: Sunday's NFL games (dev/docs/sports-data-investigation.md).
NAME_AHEAD = timedelta(days=7)
#: A name's clock with a timezone agrees within this: 60 of 61 were within 45 minutes (6.8).
NAME_AGREE = timedelta(minutes=45)
#: A date written with no timezone is a day either way.
NAME_DAY_SLACK = timedelta(days=1)
#: A name that stops naming a game this long after its start has simply moved on to the next one;
#: before it, the game is marked gone from that channel.
NAME_OVER = timedelta(hours=6)
_NAME_PREFIX = "Read from the channel's name, not a guide listing"
#: How a name match read from a row other than the one its channel shows as ends its reason.
_OTHER_ROW = "'s name for this channel."


@dataclass
class NamedChannel:
    """One name a channel has, read for a game. `channel_id` is the row the match stands on;
    `stream` is the provider channel it is of, which a name match stores; `shown` is whether
    this name is the one the channel is listed under (its lead row's own, or the name a lineup
    gave it), and `source` says whose name it is when it is not: an account's name, or "the
    lineup X"."""
    channel_id: int
    category: str | None
    name: str
    text: str
    read: event_names.ReadName
    stream: int | None = None
    shown: bool = True
    source: str = ''

    @property
    def voter(self) -> int:
        return own_key(self.channel_id) if self.stream is None else self.stream


@dataclass
class NameFound:
    channel: NamedChannel
    strength: str
    reason: str
    airing: str = SPORTS_AIRING_UNKNOWN


def _candidate_names(lt: LeagueText, now: datetime) -> list:
    """Channels not hidden whose name carries one of the league's terms or a word for its sport, or
    that sit in one of its tied categories. A tied category supplies the league, so `US| NHL PPV`'s
    names need not say NHL. LIKE only narrows; the whole-word check is in Python. Whether the
    channel's guide lists something real at a game's time is _drop_listed's question, asked once a
    name has picked the game."""
    from .database import ProviderLineupEntry
    needles = sorted(set(lt.needles) | lt.sport_words())
    conds = [Channel.name.ilike(f'%{needle}%') for needle in needles]
    listed = [ProviderLineupEntry.name.ilike(f'%{needle}%') for needle in needles]
    if lt.categories:
        conds.append(Channel.category_name.in_(list(lt.categories)))
        listed.append(ProviderLineupEntry.category.in_(list(lt.categories)))
    if not conds:
        return []
    return _named_channels(or_(*conds), or_(*listed), now)


def _named_channels(cond, lineup_cond, now: datetime, keep=None) -> list:
    """[NamedChannel] for the visible channels whose row `cond` picks, then the lineup listings
    `lineup_cond` picks (_lineup_names): what _candidate_names() and PairListings.channels() both
    read. `keep`, given a normalized name, says which are read at all: event_names.read() is the
    cost, and PairListings' joiners pick most of a provider's channels."""
    # Every visible row of a stream is read: accounts name one stream differently, and the row
    # the stream shows as can hold a name from an earlier day (dev/changelog/1579). The matches
    # are folded to one per provider channel afterwards (_one_per_stream()).
    q = (db.session.query(Channel.id, Channel.account_id, Channel.category_name, Channel.name, Channel.last_seen_at,
                          ProviderChannel.id, ProviderChannel.lead_channel_id, Account.name)
         .join(ProviderChannel, ProviderChannel.id == Channel.provider_channel_id)
         .join(Account, Account.id == Channel.account_id)
         .filter(cond, _offered()))
    rows = q.all()
    # Only a name the account's latest sync still listed: a channel the provider dropped keeps its last
    # name forever, and that name would match the next game of the same pair. A sync stamps every
    # channel it saw with one time, so the newest stamp on an account is its latest sync.
    accounts = {r[1] for r in rows}
    latest = dict(db.session.query(Channel.account_id, db.func.max(Channel.last_seen_at))
                  .filter(Channel.account_id.in_(accounts)).group_by(Channel.account_id).all()) if accounts else {}
    out = [NamedChannel(cid, cat, name, text, event_names.read(name, now), pc, cid == lead, account or '')
           for cid, account_id, cat, name, seen, pc, lead, account in rows
           if seen is None or latest.get(account_id) is None or seen >= latest[account_id]
           for text in (normalize(name),) if keep is None or keep(text)]
    return out + _lineup_names(lineup_cond, now, keep)


def _lineup_names(cond, now: datetime, keep=None) -> list:
    """The same candidates read from what the lineups call a channel (DESIGN-provider-lineups.md
    5.2: sports matching reads every name a channel has): each listing of an enabled lineup that
    is not hidden, on a channel with a visible row to stand on. A curated list is where an event
    channel's name is kept current, so it names games the accounts' own names do not. The row
    is the channel's lead; a name that is not the one the channel is shown under says which
    lineup it was read from. One query, none of it per channel."""
    from . import provider_lineups
    from .database import ProviderLineup, ProviderLineupEntry
    entry = ProviderLineupEntry
    rows = db.session.execute(
        provider_lineups.listings(Channel.id, entry.category, entry.name, ProviderChannel.id,
                                  ProviderChannel.name, ProviderLineup.name)
        .join(ProviderChannel, ProviderChannel.id == entry.provider_channel_id)
        .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
        .where(cond, _offered())).all()
    return [NamedChannel(cid, cat, name, text, event_names.read(name, now), pc,
                         name == shown, f'the lineup {lineup}')
            for cid, cat, name, pc, shown, lineup in rows
            for text in (normalize(name),) if keep is None or keep(text)]


def _one_per_stream(named: dict) -> dict:
    """{event id: [NameFound]} with one match per provider channel: a game named by several
    accounts' rows of one stream is named once, by the strongest reading, then the row the
    stream shows as, then the lowest row id. One read from another row's name says whose, since
    the name on the channel's own page is not the one that was read."""
    out = {}
    for event_id, items in named.items():
        best = {}
        for f in sorted(items, key=lambda f: (f.strength != SPORTS_MATCH_STRONG, not f.channel.shown,
                                              f.channel.channel_id)):
            best.setdefault(f.channel.voter, f)
        for f in best.values():
            if not f.channel.shown and f.channel.source and not f.reason.endswith(_OTHER_ROW):
                f.reason = f'{f.reason} Read from "{f.channel.name}", {f.channel.source}{_OTHER_ROW}'
        out[event_id] = list(best.values())
    return out


def _name_says(clock) -> str:
    return f' ({clock.text})' if clock.text else ''


def _match_name_matchups(lt: LeagueText, events: list, channels: list, trusted: bool, now: datetime,
                         clock) -> dict:
    """{event id: [NameFound]} for a league's games. A name naming more than one game is not
    matched: `NHL: MTL vs. TOR • NJ vs. NYI` is a schedule, not a slot. A name naming no league may
    take it from its two teams (league 'teams', _pair_named); in a league of schools only when the
    name's clock, with a timezone, is within DISAGREE of the game's start (_pair_fits says why).

    A name with no date is not matched when another name of the same stream gives the same two teams
    and a date that is over, and none gives one still to come (_over_already()): it is the same old
    event with its date left off."""
    pairs = defaultdict(list)
    for e in events:
        if e.home_team_id and e.away_team_id:
            pairs[(e.home_team_id, e.away_team_id) if e.home_team_id < e.away_team_id
                  else (e.away_team_id, e.home_team_id)].append(e)
    out = defaultdict(list)
    read = []
    for ch in channels:
        if lt.skips.says(sports_skips.KIND_GAME, ch.text):
            continue
        league = lt.name_evidence(ch.text, ch.category)
        if league is None:
            if not lt.pair_may_say(ch.text, ch.category):
                continue
            league = 'teams'
        named = []
        folded = None
        for pair, candidates in pairs.items():
            a, b = lt.teams.get(pair[0]), lt.teams.get(pair[1])
            if a is None or b is None:
                continue
            if league == 'teams':
                got_a, got_b = _pair_named((ch.name,), ch.text, a, b, lt)
                if got_a:
                    named.append((candidates, got_a, got_b))
                continue
            got_a, got_b = _team_in(ch.text, a, lt), _team_in(ch.text, b, lt)
            # A sport word is shared by every league of that sport, so with it a city is not enough:
            # `Football: Pittsburgh vs. Miami` is college football, not the Steelers and Dolphins.
            if got_a and got_b and (league != 'sport' or got_a == got_b == 'name'):
                # ESPN+ ranks a team after the joiner: `Football: Duke vs. #7 Miami`.
                folded = folded if folded is not None else _RANKING.sub('', _fold(ch.name))
                if _faces_off(folded, a, b, lt):
                    named.append((candidates, got_a, got_b))
        if len(named) != 1:
            continue
        read.append((ch, league, *named[0]))
    over = _over_already([(ch, candidates) for ch, _l, candidates, _a, _b in read], now)
    for ch, league, candidates, got_a, got_b in read:
        if ch.read.clock.level == event_names.LEVEL_NONE and (ch.voter, id(candidates)) in over:
            continue
        picked = _pick_by_name(ch.read.clock, candidates, now)
        if picked is None:
            continue
        event, others = picked
        if league == 'teams' and lt.schools and not (ch.read.clock.level == event_names.LEVEL_TZ
                                                     and _near_start(ch.read.clock.at, event)):
            continue
        out[event.id].append(_judge_name(event, lt, ch, league, got_a, got_b, others, trusted, clock))
    return out


def _over_already(named: list, now: datetime) -> set:
    """The (stream, pair) keys whose dated names are all over, from [(NamedChannel, the pair's games)]:
    accounts and lineups name one stream differently, and a lineup's name often leaves the date off
    (`Canucks vs Kraken` beside the accounts' `... @ Nov 19 6:10 PM`). A name of another pair says
    nothing: the row it is on may be the one left behind (dev/changelog/1579)."""
    old, ahead = set(), set()
    today = now.date()
    for ch, candidates in named:
        day = ch.read.clock.day
        if day is not None:
            (old if today - day > NAME_DAY_SLACK else ahead).add((ch.voter, id(candidates)))
    return old - ahead


#: What stands between two teams in a name that is one game: `Bills @ Vikings`, `Buccaneers at Bears`,
#: `HARBORVIEW - IRONVALE`, `Falcons-Bengals`, `Bengals vs. Falcons`, `Flamengo x Palmeiras`.
_JOINER = re.compile(r"\s*(?:vs?\.?|versus|at|@|x|[-–—])\s*")


def _fold(name: str) -> str:
    """A channel name casefolded with accents and marks off, its punctuation kept, since the joiner
    between two teams is often only an `@` or a `-`, which normalize() turns to a space."""
    text = strip_marks(name).translate(_SPELLING)
    return ''.join(ch for ch in unicodedata.normalize('NFKD', text) if not unicodedata.combining(ch)).casefold()


def _spans(folded: str, team: 'TeamText') -> list:
    """(start, end) of every whole-word mention of the team's names and city in a folded name."""
    return [s for phrase in (*team.names, team.city) if phrase for s in _phrase_spans(folded, phrase)]


def _faces_off(folded: str, a: 'TeamText', b: 'TeamText', lt: LeagueText) -> bool:
    """The two teams sit side by side with only a joiner between them. A provider's team channels name
    their market's teams with none (`NFL TEAMS| CBS BILLS GIANTS JETS NEW YORK NY`, `... CHIEFS BEARS ST.
    LOUIS MO`), and with only filler in their guide they are read by name (dev/changelog/1473)."""
    sa = _standing_spans(folded, (*a.names, a.city), lt)
    sb = _standing_spans(folded, (*b.names, b.city), lt)
    return any(_JOINER.fullmatch(folded[first[1]:second[0]])
               for x, y in ((sa, sb), (sb, sa)) for first in x for second in y if first[1] <= second[0])


def _pick_by_name(name_clock, candidates: list, now: datetime):
    """(event, how many games were in range) for the games of one pair, by what the name's clock
    allows, or None when nothing is in range. With no date, two in range go to the nearer."""
    if name_clock.level == event_names.LEVEL_TZ:
        near = [e for e in candidates if abs(name_clock.at - _anchor(e)) <= WINDOW]
        key = (lambda e: abs(name_clock.at - _anchor(e)))
    elif name_clock.level == event_names.LEVEL_DATE:
        # A date with no timezone is a day either way (`Nov 8 01:00 :Telia FI` is a North American
        # Nov 7 evening), so two games of the pair within it cannot be told apart and neither is picked.
        near = [e for e in candidates if abs(_event_day(e) - name_clock.day) <= NAME_DAY_SLACK]
        return (near[0], 1) if len(near) == 1 else None
    elif name_clock.level == event_names.LEVEL_NONE:
        near = [e for e in candidates if now - LOOKBACK <= _anchor(e) <= now + NAME_AHEAD]
        key = (lambda e: abs(_anchor(e) - now))
    else:
        raise ValueError(f'a name clock level nothing handles: {name_clock.level!r}')
    if not near:
        return None
    return min(near, key=key), len(near)


def _event_day(event):
    return event.local_date or _anchor(event).date()


def _judge_name(event, lt: LeagueText, ch: NamedChannel, league: str, got_a: str, got_b: str, in_range: int, trusted: bool,
                clock) -> NameFound:
    names = got_a == 'name' and got_b == 'name'
    if league == 'category' or names:
        strength, evidence = SPORTS_MATCH_STRONG, ('both teams by name' if names else 'both teams')
    else:
        strength = SPORTS_MATCH_WEAK
        evidence = 'the teams by city' if got_a == got_b == 'city' else 'one team by name and one by city'
    if league == 'text':
        where = 'the league named in it'
    elif league == 'sport':
        where = 'the sport named in it'
    elif league == 'category':
        where = f'its category, {ch.category}'
    elif league == 'teams':
        where, evidence = 'its two teams, whose full names no other league has', 'named side by side'
    else:
        raise ValueError(f'league evidence nothing handles: {league!r}')
    when, strength, agrees = _name_when(event, ch.read.clock, strength, in_range, trusted, clock)
    found = NameFound(ch, strength, f'{_NAME_PREFIX}: matched on {where}, {evidence}, {when}.')
    found.airing = _name_airing(lt.categories.get(ch.category), ch, agrees)
    return found


def _name_when(event, name_clock, strength: str, in_range: int, trusted: bool, clock) -> tuple:
    """(the reason's time clause, strength, whether the name's time agrees with the event's)."""
    disagrees = time_disagrees(event)
    ref = event.guide_start if disagrees else event.start_at
    checked = trusted and not disagrees and event.start_at is not None
    level = name_clock.level
    if level == event_names.LEVEL_TZ:
        said = f'the time in its name{_name_says(name_clock)}'
        if ref is None:
            return f'{said}, with no start from TheSportsDB to check it against', strength, False
        delta = name_clock.at - ref
        if abs(delta) <= NAME_AGREE:
            return said, strength, True
        off = f'{_minutes(abs(delta))} {"before" if delta < timedelta(0) else "after"} '
        if checked:
            return f'but {said} is {off}the listed start', SPORTS_MATCH_WEAK, False
        if disagrees:
            return f'and {said} is {off}the time the guide lists', strength, False
        return f'and {said} is {off}the listed start, which is not checked for this league yet', strength, False
    if level == event_names.LEVEL_DATE:
        return 'on the date in its name, which gives no timezone', strength, False
    if level == event_names.LEVEL_NONE:
        if in_range > 1:
            return (f'but its name gives no date and {in_range} meetings of these teams are within a week, so '
                    f'this is the nearest', SPORTS_MATCH_WEAK, False)
        return 'and its name gives no date, so this is the only meeting of these teams within a week', strength, False
    raise ValueError(f'a name clock level nothing handles: {level!r}')


def _name_airing(replay_category, ch: NamedChannel, agrees: bool) -> str:
    """first, replay or unknown for a channel name. Doubt is unknown, and unknown is never skipped."""
    if replay_category:
        return SPORTS_AIRING_REPLAY
    if ch.read.status in (event_names.STATUS_LIVE, event_names.STATUS_NEXT) or agrees:
        return SPORTS_AIRING_FIRST
    return SPORTS_AIRING_UNKNOWN


def _match_name_races(lt: LeagueText, events: list, channels: list) -> dict:
    """{event id: [NameFound]} for a league's field events. A race is matched on its series and the
    date in the name, so a name with no date is never matched to one: a series races most weeks.
    A race and a sprint only, each only by a name of its own kind: practice, qualifying and a
    shootout are matched by a guide listing that names them, never by a channel's name
    (dev/changelog/1633)."""
    out = defaultdict(list)
    kinds = {e.id: event_session(e).kind for e in events}
    for ch in channels:
        level = ch.read.clock.level
        if level == event_names.LEVEL_NONE or lt.skips.says(sports_skips.KIND_RACE, ch.text):
            continue
        kind = session_of(ch.text).kind
        if kind in NOT_RACES or lt.evidence(ch.text, ch.category) is None:
            continue
        if kind not in (SESSION_RACE, SESSION_SPRINT):
            raise ValueError(f'unknown session kind {kind!r}')
        if level == event_names.LEVEL_TZ:
            banded = [e for e in events if _band(e)[0] <= ch.read.clock.at < _band(e)[1]]
        else:
            banded = [e for e in events if abs(_event_day(e) - ch.read.clock.day) <= NAME_DAY_SLACK]
        # Only an event of the name's own kind is its event; one the name does not name is matched
        # only when it is the one event of any kind that day, as a guide listing is (_race_hit).
        in_band = [e for e in banded if kinds[e.id] == kind]
        if not in_band:
            continue
        # A name always carries other words (`:MAX US 04`), so unlike a guide row its words cannot
        # say it names no race; only the event's own name can say there is nothing to compare.
        words = _race_words(ch.text, lt)
        cores = {e.id: _race_words(normalize(e.name), lt) for e in in_band}
        agreeing = [e for e in in_band if cores[e.id] and cores[e.id] <= words]
        if agreeing:
            event = min(agreeing, key=lambda e: abs(_event_day(e) - ch.read.clock.day))
            strength, why = SPORTS_MATCH_STRONG, 'matched on the series and the date in it, and it names this race'
        elif len(banded) == 1 and not cores[in_band[0].id]:
            event, strength = in_band[0], SPORTS_MATCH_STRONG
            why = 'matched on the series and the date in it, the only race of the series that day'
        elif len(banded) == 1:
            event, strength = in_band[0], SPORTS_MATCH_WEAK
            why = f'matched on the series and the date in it, but TheSportsDB calls the race "{event.name}"'
        else:
            continue
        found = NameFound(ch, strength, f'{_NAME_PREFIX}: {why}.')
        found.airing = _name_airing(lt.categories.get(ch.category), ch, False)
        out[event.id].append(found)
    return out


# ---------------------------------------------------------------------------
# Team channels: a channel named for one of a game's teams and no game (6.3's team-channel row)
# ---------------------------------------------------------------------------

#: What a name of a game holds and a team's own channel never does: a word between two teams, or a
#: clock (`Bears 7:30pm`), which event_names reads as no time when no date stands beside it. Or it
#: says its games are replays.
_NOT_TEAM_ALONE = re.compile(r"(?<![\w'])(?:vs?\.?|versus|at|x|replays?)(?![\w'])|@|\d\s*[ap]\.?m\b|\b\d{1,2}:\d\d\b")
#: How many of a network's other channels have to list a game before a local station of that network
#: named for a team counts as maybe having it. Measured on 78 games of 37 stations, Dec 19-28 2026
#: (dev/changelog/2450): 39 of the 39 it carried pass at two, and 14 of the 39 it did not.
STATION_MIN_CHANNELS = 2


def _teams_alone(lt: LeagueText, ch: NamedChannel) -> list:
    """The ids of the league's teams a channel is named for, when its name says only that: a tied
    category that is not a replays one, teams by name and never by city, no date, clock or status,
    and nothing facing two teams off. A local station names several (`CBS BILLS GIANTS JETS`)."""
    if lt.categories.get(ch.category, True) or lt.evidence(ch.text, ch.category) is None:
        return []
    if ch.read.clock.level != event_names.LEVEL_NONE or ch.read.status is not None:
        return []
    if lt.skips.says(sports_skips.KIND_GAME, ch.text):
        return []
    named = [tid for tid, team in lt.teams.items() if _team_in(ch.text, team, lt) == 'name']
    if not named:
        return []
    folded = _fold(ch.name)
    if _NOT_TEAM_ALONE.search(folded) or any(
            _faces_off(folded, lt.teams[tid], other, lt)
            for tid in named for oid, other in lt.teams.items() if oid != tid):
        return []
    return named


def _streams_with_guide(streams, now: datetime) -> set:
    """The provider channels whose guide has any listing not yet over that says more than the
    channel's name. Two accounts can name one stream differently, and its guide repeats either name,
    so a listing is filler when it repeats any of them. A query per 500."""
    filler = (db.session.query(Channel.id)
              .filter(Channel.provider_channel_id == EPGEntry.provider_channel_id, _filler())
              .correlate(EPGEntry).exists())
    out = set()
    for chunk in chunked(sorted(streams), 500):
        out |= {pc for (pc,) in db.session.query(EPGEntry.provider_channel_id)
                .filter(EPGEntry.provider_channel_id.in_(chunk), EPGEntry.stop_time > now, ~filler).distinct()}
    return out


def _network_counts(results: dict, event_ids: set) -> dict:
    """{(event id, network): provider channels} over the strong listings of these games that are no
    replay, by the broadcast network their channel's name says it is a station of."""
    rows = {}
    for event_id in event_ids:
        for f in results.get(event_id, ((),))[0]:
            if f.strength == SPORTS_MATCH_STRONG and f.airing != SPORTS_AIRING_REPLAY and not f.rejected:
                rows.setdefault(f.row.channel_id, []).append((event_id, f.row.voter))
    on = defaultdict(set)
    for chunk in chunked(sorted(rows), 500):
        for cid, name in db.session.query(Channel.id, Channel.name).filter(Channel.id.in_(chunk)):
            network = event_channels.station_network(name)
            if network is not None:
                for event_id, voter in rows[cid]:
                    on[(event_id, network)].add(voter)
    return {key: len(voters) for key, voters in on.items()}


def _match_team_channels(lt: LeagueText, events: list, channels: list, results: dict, named: dict,
                         now: datetime) -> dict:
    """{event id: [NameFound]} for the channels named for one of a game's teams and no game: every
    game of that team not yet over (event_channels.GAME_LENGTH) and in reach, always weak, since
    nothing on the channel says which it has.

    A channel with a guide of its own is read by its guide alone: it lists the game or it says there
    is none, so the name adds nothing. A local station has its team's game only when its network
    does (39 of 78 games, measured), so one counts only for a game STATION_MIN_CHANNELS of the
    network's other channels list. `results` and `named` are this run's guide and name matches: a
    stream that already matches the game either way is not found a second time."""
    of_team = defaultdict(list)
    for e in events:
        if _anchor(e) + event_channels.GAME_LENGTH <= now:
            continue
        for tid in {e.home_team_id, e.away_team_id} - {0, None}:
            of_team[tid].append(e)
    alone = [(ch, tids) for ch in channels for tids in (_teams_alone(lt, ch),) if tids]
    guided = _streams_with_guide({ch.stream for ch, _t in alone if ch.stream is not None}, now)
    alone = [(ch, tids, event_channels.station_network(ch.name)) for ch, tids in alone if ch.stream not in guided]
    stations = {e.id for _ch, tids, network in alone if network for tid in tids for e in of_team[tid]}
    on_network = _network_counts(results, stations)
    out = defaultdict(list)
    for ch, tids, network in alone:
        seen = set()
        for tid in tids:
            for e in of_team[tid]:
                if e.id in seen:
                    continue
                seen.add(e.id)
                if (any(f.channel.voter == ch.voter for f in named.get(e.id, ()))
                        or any(f.row.voter == ch.voter for f in results.get(e.id, ((),))[0])):
                    continue
                team = e.home_name if tid == e.home_team_id else e.away_name
                if network is None:
                    reason = f'Named for the {team}. It has no guide listings, so it may not have this one.'
                else:
                    listing = on_network.get((e.id, network), 0)
                    if listing < STATION_MIN_CHANNELS:
                        continue
                    reason = (f'A local {network} station named for the {team}. It has no guide listings, but '
                              f'{listing} other {network} channels list this one.')
                out[e.id].append(NameFound(ch, SPORTS_MATCH_WEAK, reason))
    return out


def _event_spans(event) -> list:
    """From TheSportsDB's start (or the middle of its day) and from the guide's own start, when one is
    stored, for the event's minimum length: a listing far from TheSportsDB's time is still matched as
    a listing (6.5), and its channel must not be read by its name beside it."""
    length = timedelta(minutes=MIN_GAME_MINUTES if (event.home_team_id or event.away_team_id) else MIN_RACE_MINUTES)
    starts = {_anchor(event)} | ({event.guide_start} if event.guide_start is not None else set())
    return [(s, s + length) for s in sorted(starts)]


#: A listing this long is a day's placeholder, never a game's own block (_drop_listed()).
_ALL_DAY = timedelta(hours=12)


def _says_over():
    """A listing that says the channel's last game is over: `Game Has Ended`, or a score card
    opening `FINAL:`. Not any title with the word in it, since `Snooker: Final` is a program."""
    title = db.func.lower(db.func.trim(EPGEntry.title))
    return or_(title == 'game has ended', title.like('final:%'))


def _drop_listed(named: dict, events: dict) -> dict:
    """The name matches whose channel's guide has nothing real at the event's time: a channel with a
    listing then is read by its listing (6.3), never by its name as well. Asked per event rather than
    per channel, since an event channel renamed for its next game keeps its earlier blocks under its
    former name (`NCAAF 27:` before `NCAAF 27: 1pm Arkansas State at Coastal Carolina`), which no
    longer equal its name and so are not filler. Asking whether the channel had any real row at all
    left 10 of 2026-11-14's college football games matched to nothing (dev/changelog/1562).

    A block of _ALL_DAY or longer says nothing about when a game is on, so it is not a listing in
    this sense: a curator's guide fills an event channel with 24-hour "No Game Today" blocks, and
    the stream's guide is every account's row's (dev/changelog/2039), so reading those as listings
    took the name away from every copy of the channel (20 event channels of one evening's NHL
    games on a copy of prod).

    Nor is a listing that says the last game is over (_says_over()): a curated guide repeats it in
    6-hour blocks after the channel has been renamed for its next game (dev/changelog/2039)."""
    ids = sorted({f.channel.channel_id for items in named.values() for f in items})
    if not ids:
        return named
    spans = {eid: _event_spans(events[eid]) for eid, items in named.items() if items}
    lo = min(s[0] for each in spans.values() for s in each)
    hi = max(s[1] for each in spans.values() for s in each)
    listed = defaultdict(list)
    for chunk in chunked(ids, 500):
        for channel_id, start, stop in (
                db.session.query(Channel.id, EPGEntry.start_time, EPGEntry.stop_time)
                .join(EPGEntry, EPGEntry.provider_channel_id == Channel.provider_channel_id)
                .filter(Channel.id.in_(chunk), EPGEntry.start_time < hi, EPGEntry.stop_time > lo,
                        ~_filler(), ~_says_over()).all()):
            if stop - start < _ALL_DAY:
                listed[channel_id].append((start, stop))
    return {eid: [f for f in items
                  if not any(start < hi_ and stop > lo_ for start, stop in listed[f.channel.channel_id]
                             for lo_, hi_ in spans[eid])]
            for eid, items in named.items()}


# ---------------------------------------------------------------------------
# Storing
# ---------------------------------------------------------------------------

def _log_behind(event, behind):
    """Say when a game starts or stops going by TheSportsDB's time over a guide still listing its
    old one (dev/changelog/1623). Called only on a change, so a run does not repeat it."""
    if behind is not None:
        log.warning('Sports match: TheSportsDB moved %s (event %s) from %s to %s UTC and the guide still '
                    'lists it at %s UTC; going by TheSportsDB', event.name, event.tsdb_id,
                    _utc(event.previous_start), _utc(event.start_at), _utc(behind))
    else:
        log.info("Sports match: the guide no longer lists %s (event %s) at TheSportsDB's old time",
                 event.name, event.tsdb_id)


def _log_kept(event):
    """Say once per move that a game TheSportsDB moved after it had started keeps its start
    (kept_start)."""
    log.warning('Sports match: TheSportsDB moved %s (event %s) from %s to %s UTC after it had started at '
                '%s UTC; it keeps that start', event.name, event.tsdb_id, _utc(event.previous_start),
                _utc(event.start_at), _utc(event.guide_start))


def _utc(when) -> str:
    return when.strftime('%Y-%m-%d %H:%M') if when else 'none'


def _offered_streams(provider_channel_ids) -> set:
    """Those of these provider channels a match may be stored for now: still stored, with a
    visible row. The candidates were read before a run's pauses, and a channel whose last row
    went or was hidden since is not offered. A provider channel's id is never reused, so no
    later channel can inherit a match. One query per 900."""
    out = set()
    for chunk in chunked(sorted({i for i in provider_channel_ids if i is not None and i > 0}), 900):
        out |= {pc for (pc,) in db.session.query(ProviderChannel.id)
                .join(Channel, Channel.id == ProviderChannel.lead_channel_id)
                .filter(ProviderChannel.id.in_(chunk), _offered())}
    return out


@retry_on_locked(retry_stale=True)
def _store_event(event_id: int, found: list, guide_start, guide_channels: int, now: datetime,
                 behind=None, covered: dict = None) -> tuple:
    """One event's matches in one commit: found rows updated or added, rows no longer found marked
    gone (never deleted, so a provider blip does not lose a recording's reason), and rejected rows
    kept rejected. A match a standing answer covers (`covered`, channel_avoids.covered()) is rejected
    by that answer. Returns (added, gone). The anchor is UNIQUE by the partial index on the table, so
    keying the existing rows on it is safe."""
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        db.session.rollback()
        return 0, 0
    existing = {(m.provider_channel_id, m.program_start_time, m.title_key): m for m in SportsMatch.query.filter_by(
        event_id=event_id, kind=SPORTS_MATCH_KIND_GUIDE).all()}
    alive = _offered_streams(f.row.voter for f in found)
    seen, added = set(), 0
    for f in found:
        if f.row.voter not in alive:
            continue
        key = (f.row.voter, f.row.start, title_key(f.row.title))
        if key in seen:
            continue
        seen.add(key)
        match = existing.get(key)
        if match is None:
            # provider-channel-write-ok: a match's pointer, not a channel row's
            match = SportsMatch(event_id=event_id, provider_channel_id=f.row.voter, kind=SPORTS_MATCH_KIND_GUIDE,
                                program_start_time=f.row.start, title_key=key[2], first_seen=now)
            db.session.add(match)
            added += 1
        match.program_stop_time = f.row.stop
        match.episode_key = title_key(f.row.sub_title)
        match.program_title = strip_marks(f.row.title)[:512]
        match.program_sub_title = strip_marks(f.row.sub_title)[:512] or None
        match.strength, match.airing, match.reason = f.strength, f.airing, f.reason
        match.last_seen = now
        match.gone_since = None
        _apply_answer(match, covered, now)
    gone = 0
    for key, match in existing.items():
        # Only a row the guide should still hold is gone; a past one simply aged out of the guide.
        if key not in seen and match.gone_since is None and (match.program_stop_time or now) > now:
            match.gone_since = now
            gone += 1
    # Written even when None: a start the guide no longer gives, before the game has aired, is
    # cleared rather than kept, so the game falls back to TheSportsDB's time (dev/changelog/1620).
    # One that has aired arrives here already kept by _settled_start.
    event.guide_start, event.guide_channels = guide_start, (guide_channels if guide_start is not None else None)
    if behind != event.guide_behind_start:
        _log_behind(event, behind)
    event.guide_behind_start = behind
    db.session.commit()
    return added, gone


@retry_on_locked(retry_stale=True)
def _store_names(event_ids: list, found: dict, now: datetime, covered: dict = None,
                 kind: str = SPORTS_MATCH_KIND_CHANNEL_NAME) -> tuple:
    """A league's channel-name matches in one commit, or its team channels' with `kind`, for the
    events a name could still name: found rows updated or added by (event, provider channel), so a
    rename moves the same row and a rejection survives it, and a match a standing answer covers is
    rejected by it; a row no longer found is marked gone while its game is still to come, and simply
    left once the game is over and the name has moved on. `found` holds one match per provider
    channel (_one_per_stream()). Returns (added, gone). The anchor is UNIQUE by the partial index
    each kind has on the table, so keying the existing rows on it is safe."""
    if not event_ids:
        db.session.rollback()
        return 0, 0
    events = {e.id: e for e in SportsEvent.query.filter(SportsEvent.id.in_(event_ids)).all()}
    existing = {(m.event_id, m.provider_channel_id): m for m in SportsMatch.query.filter(
        SportsMatch.event_id.in_(event_ids), SportsMatch.kind == kind).all()}
    alive = _offered_streams(f.channel.voter for items in found.values() for f in items)
    seen, added = set(), 0
    for event_id, items in found.items():
        if event_id not in events:
            continue
        for f in items:
            key = (event_id, f.channel.voter)
            if f.channel.voter not in alive or key in seen:
                continue
            seen.add(key)
            match = existing.get(key)
            if match is None:
                # provider-channel-write-ok: a match's pointer, not a channel row's
                match = SportsMatch(event_id=event_id, provider_channel_id=f.channel.voter,
                                    kind=kind, first_seen=now)
                db.session.add(match)
                added += 1
            match.program_start_time = f.channel.read.clock.at
            match.program_stop_time = None
            match.title_key = title_key(f.channel.name)
            match.episode_key = ''
            match.program_title = strip_marks(f.channel.name)[:512]
            match.program_sub_title = None
            match.strength, match.airing, match.reason = f.strength, f.airing, f.reason
            match.last_seen = now
            match.gone_since = None
            _apply_answer(match, covered, now)
    gone = 0
    for key, match in existing.items():
        event = events.get(key[0])
        if key in seen or match.gone_since is not None or event is None:
            continue
        if _anchor(event) + NAME_OVER > now:
            match.gone_since = now
            gone += 1
    db.session.commit()
    return added, gone


@retry_on_locked()
def _store_trust(league_id: int, now: datetime):
    """Count events, not rows: the last 30 the guide identified, whether or not their time agreed,
    so a trusted league's wrong times are counted and it can lose its trust (7)."""
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        db.session.rollback()
        return
    # A game the guide still lists at TheSportsDB's old time says nothing about the league's times:
    # its guide start is TheSportsDB's own (dev/changelog/1623). Nor does one TheSportsDB moved after
    # it started, whose guide start is kept from before the move (dev/changelog/1626).
    q = (db.session.query(SportsEvent.start_at, SportsEvent.guide_start, SportsEvent.previous_start,
                          SportsEvent.start_changed_at)
         .filter(SportsEvent.league_id == league_id, SportsEvent.guide_start.isnot(None),
                 SportsEvent.guide_behind_start.is_(None))
         .order_by(SportsEvent.guide_start.desc()))
    rows = []
    for row in q.yield_per(100):
        if not kept_start(row):
            rows.append((row.start_at, row.guide_start))
            if len(rows) == TRUST_KEEP:
                break
    league.trust_sample = len(rows)
    league.trust_agreed = sum(1 for start, guide in rows if start is not None and abs(guide - start) <= AGREE)
    league.trust_measured_at = now
    db.session.commit()


@retry_on_locked()
def _store_note(note: str, now: datetime, ran: bool):
    state = db.session.get(SportsState, 1)
    if state is None:
        db.session.rollback()
        return
    state.match_note = note
    if ran:
        state.last_match_at = now
    db.session.commit()


# ---------------------------------------------------------------------------
# A run
# ---------------------------------------------------------------------------

def _events_in_range(league_id: int, lo: datetime, hi: datetime) -> list:
    return SportsEvent.query.filter(
        SportsEvent.league_id == league_id,
        or_(SportsEvent.start_at.between(lo, hi),
            (SportsEvent.start_at.is_(None) & SportsEvent.local_date.between(lo.date(), hi.date())))).all()


class _Rejected:
    """The guide listings a person said are not a game, for the judges' `in` test on an anchor
    (_anchor_key): the matches already rejected, and every listing of a provider channel a
    standing answer keeps off that game (app/channel_avoids.py), so a listing found for the first
    time this run takes no part in the vote either. Only `in` is asked of it."""

    def __init__(self, anchors: set, covered: dict):
        self.anchors, self.covered = anchors, covered

    def __contains__(self, key) -> bool:
        return key in self.anchors or key[1] in self.covered.get(key[0], ())


def _rejected_anchors(events: list, covered: dict = None) -> _Rejected:
    """What a person rejected for these events: the anchors of the guide rows marked a wrong match,
    and the channels a standing answer keeps off each (`covered`, channel_avoids.covered(), read
    here when not handed in)."""
    ids = [e.id for e in events]
    anchors = {(m.event_id, m.provider_channel_id, m.program_start_time, m.title_key) for m in SportsMatch.query.filter(
        SportsMatch.event_id.in_(ids), SportsMatch.kind == SPORTS_MATCH_KIND_GUIDE,
        SportsMatch.rejected_at.isnot(None)).all()}
    return _Rejected(anchors, channel_avoids.covered(ids) if covered is None else covered)


def _apply_answer(match, covered, now: datetime) -> None:
    """Reject `match` when a standing answer keeps its provider channel off its game and nothing
    has rejected it yet, naming the answer, so the answer's Undo takes it back
    (dev/changelog/1889). A person's own Wrong match and another answer's rejection are left as
    they are. One an answer rejected that no answer covers any more counts again: a one-copy
    answer keeps a match off only while it leaves the stream no other visible row, and another
    account's row can join the stream later (dev/changelog/2044). Only for an answer that was
    standing when `covered` was read (`covered.answers`): the run reads it once, before its
    pauses, and one given since has rejected what it covers itself and is not in it. `covered`
    is channel_avoids.covered() for the run's events; None, from a caller that read no
    answers, changes nothing."""
    if covered is None:
        return
    avoid_id = covered.get(match.event_id, {}).get(match.provider_channel_id)
    if avoid_id is not None and match.rejected_at is None:
        match.rejected_at = now
        match.avoid_id = avoid_id
    elif avoid_id is None and match.avoid_id is not None and match.avoid_id in getattr(covered, 'answers', ()):
        match.rejected_at = match.avoid_id = None


def match_league(league_id: int, now: datetime, pause: float = PAUSE_SECONDS, clock=None,
                 last_run: datetime = None, skip_rules=None, pairs: 'PairListings' = None) -> dict:
    """Match one league's events that the guide can still hold, then the event channels whose names
    name one. Returns counts for the run's note. `clock` writes a time into a reason sentence, in the
    display timezone; run() builds it once, as it does `skip_rules` (app/sports_skips.py). `last_run`
    is when the last run finished, so a game TheSportsDB moved after it started is logged on the
    first run to see the move, not every run. `pairs` is the run's one PairListings, shared by every
    league; a league matched alone reads its own."""
    clock = clock or _clock()
    empty = {'events': 0, 'matched': 0, 'rows': 0, 'named': 0, 'channels': 0, 'team_channels': 0, 'lookups': 0,
             'behind': 0, 'kept': 0}
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return empty
    # An empty guide still runs, so what it no longer lists is marked gone.
    guide_end = db.session.query(db.func.max(EPGEntry.start_time)).scalar() or now
    events = _events_in_range(league_id, now - LOOKBACK, max(guide_end, now) + WINDOW)
    name_events = _events_in_range(league_id, now - LOOKBACK, now + NAME_AHEAD)
    from .sports_data import capped_spans
    # Clipped to the guide still to come: a round cut with every game already started reaches to
    # datetime.max, and its stored games can all be over (the NBA's round 0, dev/changelog/1550).
    capped = [(max(lo, now - LOOKBACK), min(hi, max(guide_end, now) + WINDOW)) for lo, hi in capped_spans(league_id)]
    capped = [(lo, hi) for lo, hi in capped if lo <= hi]
    retired = _retire_past_guide(league_id, guide_end, now)
    if not events and not name_events and not capped:
        return {**empty, 'retired': retired}
    leagues = SportsLeague.query.all()
    lt = _league_text(league, [o for o in leagues if o.id != league.id], SportsLeagueCategory.query.all(),
                      skip_rules or sports_skips.SkipRules())
    _load_teams(lt, list({e.id: e for e in events + name_events}.values()), every_team=bool(capped))
    _load_bowls(lt, events)
    _load_shared_ids(lt)
    pairs = pairs or PairListings(now)
    lt.foreign = pairs.foreign_to(league_id)
    trusted = league_trusted(league)
    # A game TheSportsDB has dropped and ESPN calls off is judged by nobody and found nowhere, so
    # its matches are marked gone below and its listings are free for another game.
    from .sports_times import off_in_both
    off = {e.id for e in events + name_events if off_in_both(e)}
    matchups = [e for e in events if e.id not in off and (e.home_team_id or e.away_team_id)]
    fields = [e for e in events if e.id not in off and not (e.home_team_id or e.away_team_id)]
    name_judged = [e for e in name_events if e.id not in off]
    results = {}
    rows = []
    pair_rows = []
    hits = {}
    unstored = []
    kept = 0
    spans = [(_anchor(e) - WINDOW, _anchor(e) + WINDOW) for e in matchups] + [_band(e) for e in fields] + capped
    if spans:
        rows = _candidate_rows(lt, min(s[0] for s in spans), max(s[1] for s in spans))
    if matchups:
        pair_rows = pairs.rows(min(_anchor(e) for e in matchups) - WINDOW, max(_anchor(e) for e in matchups) + WINDOW)
    # The standing answers, read once for the run: one given during its pauses rejected what it
    # covered then itself (channel_avoids.keep()), is left alone by this run (_apply_answer()
    # touches only the answers read here), and the next run reads it here.
    covered = channel_avoids.covered([e.id for e in events] + [e.id for e in name_events])
    if events:
        rejected = _rejected_anchors(events, covered)
        hits = _identify_matchups(lt, matchups, rows, pair_rows, now)
        for event in matchups:
            results[event.id] = _judge_matchup(event, lt, hits.get(event.id, []), trusted, now, clock, rejected)
            if kept_start(event):
                kept += 1
                if last_run is None or event.start_changed_at > last_run:
                    _log_kept(event)
        field_results = _judge_field_events(lt, fields, rows, trusted, now, _weekends(league_id, fields), rejected)
        for event in fields:
            unheard = (([], event.guide_start, event.guide_channels or 0) if kept_start(event)
                       else ([], *_settled_start(event, None, 0, now)))
            results[event.id] = (*(field_results.get(event.id) or unheard), None)
        for event in events:
            if event.id in off:
                results[event.id] = ([], None, 0, None)
    if capped:
        unstored = _unstored_games(lt, rows, hits, capped, now)
    # A name is judged against the guide start already stored, so an event whose time disagrees is
    # at worst one run behind.
    named, teams = {}, {}
    if name_events:
        channels = own = _candidate_names(lt, now)
        seen = {(c.channel_id, c.name, c.source) for c in channels}
        channels = own + [c for c in pairs.channels() if (c.channel_id, c.name, c.source) not in seen]
        named = _match_name_matchups(lt, [e for e in name_judged if e.home_team_id or e.away_team_id],
                                     channels, trusted, now, clock)
        named.update(_match_name_races(lt, [e for e in name_judged if not (e.home_team_id or e.away_team_id)],
                                       channels))
        named = _one_per_stream(_drop_listed(named, {e.id: e for e in name_judged}))
        teams = _one_per_stream(_match_team_channels(
            lt, [e for e in name_judged if e.home_team_id or e.away_team_id], own, results, named, now))
    db.session.rollback()   # no read transaction held across the writes and pauses below

    matched = rows_matched = 0
    behind = 0
    for event_id, (found, guide_start, channels_n, behind_start) in results.items():
        _store_event(event_id, found, guide_start, channels_n, now, behind_start, covered)
        behind += behind_start is not None
        matched += bool(found)
        rows_matched += len(found)
        if pause:
            time_mod.sleep(pause)
    _store_names([e.id for e in name_events], named, now, covered)
    _store_names([e.id for e in name_events], teams, now, covered, SPORTS_MATCH_KIND_TEAM_CHANNEL)
    _store_trust(league_id, now)
    from .sports_data import queue_guide_lookups
    lookups = queue_guide_lookups(league_id, unstored, now) if unstored else 0
    return {'events': len(events), 'matched': matched, 'rows': rows_matched,
            'named': sum(1 for items in named.values() if items),
            'channels': len({f.channel.voter for items in named.values() for f in items}),
            'team_channels': len({f.channel.voter for items in teams.values() for f in items}),
            'lookups': lookups, 'behind': behind, 'kept': kept, 'retired': retired, 'off': len(off)}


@retry_on_locked()
def _retire_past_guide(league_id: int, guide_end: datetime, now: datetime) -> int:
    """Mark gone this league's guide matches on listings that start after the guide's last start;
    how many. A run judges only the games the guide can still hold, and _store_event() marks a match
    gone only for a game it judges, so when the whole guide gets shorter (a source stopped on every
    account that read it) a game past the new end kept matches on listings that no longer exist and
    was counted as carried (dev/docs/BUGS.md 2026-12-23, dev/changelog/2222). No listing starts after
    `guide_end`, the latest start in the guide, so nothing a run could find is touched; the game is
    matched again when the guide grows back to it."""
    of_league = db.session.query(SportsEvent.id).filter(SportsEvent.league_id == league_id)
    n = (SportsMatch.query.filter(SportsMatch.kind == SPORTS_MATCH_KIND_GUIDE, SportsMatch.gone_since.is_(None),
                                  SportsMatch.program_start_time > guide_end,
                                  SportsMatch.event_id.in_(of_league))
         .update({SportsMatch.gone_since: now}, synchronize_session=False))
    # The start such a game was given came from those listings, so it goes with them, as
    # _store_event() clears a start the guide no longer gives.
    (SportsEvent.query.filter(SportsEvent.league_id == league_id, SportsEvent.guide_start > guide_end)
     .update({SportsEvent.guide_start: None, SportsEvent.guide_channels: None}, synchronize_session=False))
    db.session.commit()
    if n:
        log.info('Sports match: league %d had %d match(es) on listings past the end of the guide, marked gone',
                 league_id, n)
    return n


def run(now: datetime = None, pause: float = PAUSE_SECONDS) -> str:
    """One matching run over every league with events. Returns the note it stored."""
    from .scheduler import queue_sports_match
    now = now or datetime.utcnow()
    ticket = admission.try_start(admission.KIND_SPORTS_MATCH, 'sports schedules')
    if not ticket.granted:
        note = f'Waiting: {ticket.reason}. Tries again in {RETRY_MINUTES} minutes.'
        queue_sports_match(RETRY_MINUTES * 60, 'its last run was refused')
        _store_note(note, now, ran=False)
        log.info('Sports match deferred: %s', ticket.reason)
        return note
    started = time_mod.monotonic()
    try:
        clock = _clock()
        skip_rules = sports_skips.SkipRules()
        league_ids = [i for (i,) in db.session.query(SportsEvent.league_id).distinct().all()]
        state = db.session.get(SportsState, 1)
        last_run = state.last_match_at if state is not None else None
        db.session.rollback()
        totals = Counter()
        failed = []
        pairs = PairListings(now)
        for league_id in league_ids:
            # One league's failure is that league's: it is logged and named in the note, and
            # the other leagues still match (dev/docs/BUGS.md 2026-12-07 @ 04:03:40 PM).
            try:
                totals.update(match_league(league_id, now, pause, clock, last_run, skip_rules, pairs))
            except Exception as exc:  # noqa: BLE001 - logged with its traceback and named
                db.session.rollback()
                log.exception('Sports match: league %d stopped with an error', league_id)
                failed.append((league_id, type(exc).__name__))
        from .sports_data import ROUND_ROW_CAP, link_unfinished_recordings
        linked = link_unfinished_recordings(now)
        # Automated recordings of a game follow the time it goes by (dev/changelog/1631).
        from .sports_follow import follow_guarded
        followed = follow_guarded(now=now)
        queue_rule_checks(league_ids)
        # A guide match is what gives a field event its time, so a league's numbered channels on
        # the output feed take their new games here as well as at a schedule update.
        from .output_feed import guide_horizon
        from .sports_feed import place_all_guarded
        place_all_guarded(now, guide_horizon())
        seconds = time_mod.monotonic() - started
        note = (f'Found {counted(totals["matched"], "event")} of {totals["events"]} in the guide, on '
                f'{counted(totals["rows"], "listing")}, in {seconds:.1f} seconds.')
        if totals['channels']:
            note += (f' {counted(totals["named"], "event")} named by {counted(totals["channels"], "event channel")}, '
                     f'read from their names.')
        if totals['team_channels']:
            note += (f' {counted(totals["team_channels"], "team channel")} with no guide listings may have '
                     f'{"its" if totals["team_channels"] == 1 else "their"} team\'s games.')
        if totals['behind']:
            note += (f' {counted(totals["behind"], "game")} TheSportsDB has moved still listed at the old time, '
                     f"going by TheSportsDB's.")
        if totals['kept']:
            one = totals['kept'] == 1
            note += (f' {counted(totals["kept"], "game")} TheSportsDB moved after '
                     f'{"it had started keeps its start" if one else "they had started keep their start"}.')
        if linked:
            note += f' Linked {counted(linked, "recording")} to its event.'
        if followed.get('moved') or followed.get('added') or followed.get('removed'):
            note += (f' Moved {counted(followed.get("moved", 0), "recording")} to its game\'s time'
                     + (f', added {counted(followed["added"], "second recording")}' if followed.get('added') else '')
                     + (f', removed {counted(followed["removed"], "second recording")}' if followed.get('removed') else '')
                     + '.')
        if totals['retired']:
            note += (f' Marked {counted(totals["retired"], "match", "matches")} gone on listings past the end of '
                     f'the guide.')
        if totals['off']:
            note += (f' Left out {counted(totals["off"], "game")} that TheSportsDB no longer lists and ESPN '
                     'calls off.')
        if totals['lookups']:
            note += (f' Queued {counted(totals["lookups"], "lookup")} by name for games the guide lists where '
                     f"TheSportsDB's schedule came back cut at {ROUND_ROW_CAP} games.")
        if failed:
            names = dict(db.session.query(SportsLeague.id, SportsLeague.name).filter(
                SportsLeague.id.in_([i for i, _ in failed])))
            db.session.rollback()
            note += (f' {counted(len(failed), "league")} stopped with an error and kept the matches '
                     f'of the run before: ' + ', '.join(f'{names.get(i, f"league {i}")} ({kind})'
                                                         for i, kind in failed)
                     + '. The log has the details.')
        _store_note(note, now, ran=True)
        log.info('Sports match: %s', note)
        return note
    except Exception as exc:  # re-raised: this only keeps the page from showing the last good run
        db.session.rollback()
        log.exception('Sports match stopped')
        _store_note(f'The last run stopped with an error ({type(exc).__name__}). Matches from the run before '
                    f'it are kept, and the next sync, guide import or schedule update tries again.', now, ran=False)
        raise
    finally:
        admission.release(ticket)


def queue_rule_checks(league_ids: list, why: str = 'TheSportsDB matches were updated'):
    """A rule that names a league judges its listings by these matches (design 10), and the guide
    import's own check can run before this matcher has caught up with it. So a run over a league an
    enabled rule names asks for one more check, which several asks fold into (dev/changelog/1490)."""
    from .database import AutoRule
    if not league_ids:
        return
    named = db.session.query(AutoRule.id).filter(AutoRule.enabled.is_(True),
                                                 AutoRule.sports_league_id.in_(league_ids)).first()
    db.session.rollback()
    if named is not None:
        from .auto_rules import queue_evaluation
        queue_evaluation(why)


def _clock():
    tz, h24 = get_display_tz(), is_24h()
    return lambda dt: format_local(dt, 'clock', tz=tz, h24=h24)


# ---------------------------------------------------------------------------
# Each EPG source on its own: which followed games it would match (dev/changelog/1726)
# ---------------------------------------------------------------------------

@dataclass
class Listed:
    """One followed game as one source lists it: the channels, and whether any is a live airing."""
    channels: set
    live: bool


@dataclass
class SourceGames:
    #: {event id: its local day (sports_data.game_day())} for every followed game still to come
    #: the guide could hold.
    followed: dict
    #: {source id: {event id: Listed}} for the followed games each source lists.
    listed: dict


def _followed_teams() -> dict:
    """{league id: {followed team id, 0 for the whole league}}."""
    from .database import SportsFollow
    out = defaultdict(set)
    for league_id, team in db.session.query(SportsFollow.league_id, SportsFollow.team_tsdb_id):
        out[league_id].add(team)
    return out


def source_games(account_id: int, source_ids, now: datetime, skip_rules=None) -> SourceGames:
    """Which followed games still to come each source would match for this account's channels,
    judged by the matcher's own steps over that source's listings alone: the first source's and
    a continuing one's from the guide, the rest from the alternates, both through
    _candidate_rows(), and the rows that may name a game by its two teams alone through one
    PairListings per source and table, shared by every league. A dry run that writes nothing, so no
    run's matches change.

    Every event a run would judge is judged, followed or not, since a listing goes to the nearest
    game of its pair (_identify_matchups); only followed games still to come are counted. A listing
    a person marked a wrong match is not counted. Channels read by their names are not a source's,
    and are name_games()'s. Costs one query per league, source and table: 6.7 s for prod's account 5
    and its three sources over six followed leagues, nearly all of it the queries."""
    from .database import EpgAlternateEntry
    from .sports_data import game_day, is_followed, still_ahead
    source_ids = list(source_ids)
    out = SourceGames({}, {sid: {} for sid in source_ids})
    follows = _followed_teams()
    if not follows or not source_ids:
        return out
    # The account's channels are the provider channels it carries: a listing is the stream's, read
    # on its lead row, which may be another account's (dev/changelog/2039).
    carried = (db.session.query(Channel.provider_channel_id)
               .filter(Channel.account_id == account_id, Channel.provider_channel_id.isnot(None))
               .scalar_subquery())
    ends = [db.session.query(db.func.max(EPGEntry.start_time)).scalar(),
            db.session.query(db.func.max(EpgAlternateEntry.start_time))
            .filter(EpgAlternateEntry.source_id.in_(source_ids)).scalar()]
    guide_end = max([e for e in ends if e is not None] + [now])
    leagues = SportsLeague.query.all()
    categories = SportsLeagueCategory.query.all()
    skip_rules = skip_rules or sports_skips.SkipRules()
    clock, tz = _clock(), get_display_tz()
    pair_reads = {}
    for league in leagues:
        teams = follows.get(league.id)
        if not teams:
            continue
        events = _events_in_range(league.id, now - LOOKBACK, guide_end + WINDOW)
        ahead = {e.id: game_day(e, tz) for e in events if is_followed(e, teams) and still_ahead(e, now, tz)}
        if not ahead:
            continue
        out.followed.update(ahead)
        lt = _league_text(league, [o for o in leagues if o.id != league.id], categories, skip_rules)
        _load_teams(lt, events)
        _load_bowls(lt, events)
        _load_shared_ids(lt)
        trusted = league_trusted(league)
        matchup_lo = min((_anchor(e) for e in events if e.home_team_id or e.away_team_id), default=None)
        matchups = [e for e in events if e.home_team_id or e.away_team_id]
        fields = [e for e in events if not (e.home_team_id or e.away_team_id)]
        spans = [(_anchor(e) - WINDOW, _anchor(e) + WINDOW) for e in matchups] + [_band(e) for e in fields]
        lo, hi = min(s[0] for s in spans), max(s[1] for s in spans)
        rejected = _rejected_anchors(events)
        weekends = _weekends(league.id, fields)
        for sid in source_ids:
            rows, pair_rows = [], []
            for model in (EPGEntry, EpgAlternateEntry):
                # The source compared plainly, never through epg_sources.of_sources(): with no
                # channel named, the guide's source index bounded by stop_time reads the least.
                # A row starting at or after `lo` stops after it, so the bound drops nothing.
                scope = (model.provider_channel_id.in_(carried), model.source_id == sid)
                rows += _candidate_rows(lt, lo, hi, model, (*scope, model.stop_time > lo))
                if matchup_lo is not None:
                    reads = pair_reads.get((sid, model))
                    if reads is None:
                        reads = pair_reads[(sid, model)] = PairListings(now, model, scope,
                                                                        next(iter(pair_reads.values()), None))
                    lt.foreign = reads.foreign_to(league.id)
                    pair_rows += reads.rows(matchup_lo - WINDOW, hi)
            hits = _identify_matchups(lt, matchups, rows, pair_rows, now)
            found = {e.id: _judge_matchup(e, lt, hits.get(e.id, []), trusted, now, clock, rejected)[0]
                     for e in matchups}
            for event_id, judged in _judge_field_events(lt, fields, rows, trusted, now, weekends, rejected).items():
                found[event_id] = judged[0]
            for event_id in ahead:
                kept = [f for f in found.get(event_id, ()) if not f.rejected]
                if kept:
                    out.listed[sid][event_id] = Listed({f.row.channel_id for f in kept},
                                                       any(f.airing == SPORTS_AIRING_FIRST for f in kept))
        db.session.rollback()   # no read transaction held between leagues
    return out


def name_games(account_id: int, now: datetime) -> dict:
    """{event id: {channel ids}} for the followed games still to come that this account's
    channels name, as the last run stored them: not gone, not marked a wrong match, on a channel
    not hidden. A name match is the provider channel's, so the account's rows of a stream another
    account's name names count too. A name is read only where the guide has nothing real at the game's time
    (_drop_listed), so it belongs to no one source. Two queries."""
    from .sports_data import is_followed, still_ahead
    follows = _followed_teams()
    if not follows:
        return {}
    tz = get_display_tz()
    out = defaultdict(set)
    rows = (on_carriers(db.session.query(Channel.id, SportsEvent).select_from(SportsMatch)
                        .join(SportsEvent, SportsEvent.id == SportsMatch.event_id))
            .filter(Channel.account_id == account_id, SportsMatch.kind == SPORTS_MATCH_KIND_CHANNEL_NAME,
                    SportsMatch.gone_since.is_(None), SportsMatch.rejected_at.is_(None), _offered(),
                    SportsEvent.league_id.in_(list(follows))))
    for channel_id, event in rows:
        if is_followed(event, follows[event.league_id]) and still_ahead(event, now, tz):
            out[event.id].add(channel_id)
    return dict(out)


def run_needed() -> bool:
    """Anything to match: an event is stored. Read by the import hook before it queues a run."""
    return db.session.query(SportsEvent.id).first() is not None


# ---------------------------------------------------------------------------
# What the league page reads and a person writes (design 5.1, 5.2, 11)
# ---------------------------------------------------------------------------

def _live_matches():
    """The guide matches that count: still listed, and not marked a wrong match."""
    return SportsMatch.query.filter(SportsMatch.kind == SPORTS_MATCH_KIND_GUIDE, SportsMatch.gone_since.is_(None),
                                    SportsMatch.rejected_at.is_(None))


def _carrying(now):
    """Whether a guide match, joined to its SportsEvent, is one a game is carried on at `now`: a
    strong match that is not a replay and not over, starting no later than GAME_LISTING_LOOK_AHEAD
    past the game's guide start, or past `now` once that is later - the horizon
    recorder.event_failover_channels() walks. A game with no guide start has no horizon to measure
    from, so every such listing counts. The one definition behind the league page's count and a
    game's channel list and health check saying how they differ from it (game_check.walk_note()).
    `now` is a datetime, or a SQL time expression read per row (carried_at_start())."""
    from .recorder import GAME_LISTING_LOOK_AHEAD
    start = SportsEvent.guide_start
    # julianday() rather than a string compare: a stored time carries microseconds and datetime()'s
    # answer does not. Half a second of slack absorbs the float's rounding at the exact horizon.
    ahead = (GAME_LISTING_LOOK_AHEAD.total_seconds() + 0.5) / 86400
    at = db.func.julianday(now)
    return ((SportsMatch.strength == SPORTS_MATCH_STRONG) & (SportsMatch.airing != SPORTS_AIRING_REPLAY)
            & (db.func.julianday(SportsMatch.program_stop_time) > at)
            & or_(start.is_(None),
                  db.func.julianday(SportsMatch.program_start_time) <= db.func.max(db.func.julianday(start), at) + ahead))


#: What a guide listing of a game is to it at a moment, in the order a channel is placed under: a
#: channel with listings of several kinds is counted once, under the first (dev/changelog/1845).
#: CARRYING is _carrying() exactly; LATER is strong, not a replay and not over, but starting past
#: its horizon; AIRED is strong and not a replay, and over; REPLAY is a strong replay; LOOSER is a
#: weak match, whatever its airing.
LISTING_CARRYING = 'carrying'
LISTING_LATER = 'later'
LISTING_AIRED = 'aired'
LISTING_REPLAY = 'replay'
LISTING_LOOSER = 'looser'
LISTING_KINDS = (LISTING_CARRYING, LISTING_LATER, LISTING_AIRED, LISTING_REPLAY, LISTING_LOOSER)


def _kind_rank(now: datetime):
    """A guide match's place in LISTING_KINDS at `now`, as a SQL expression over the match joined to
    its SportsEvent: the one definition the league page's counts and the listings dialog share.
    Carrying is tested first and is _carrying() itself, so the two never disagree."""
    return db.case((_carrying(now), LISTING_KINDS.index(LISTING_CARRYING)),
                   (SportsMatch.strength != SPORTS_MATCH_STRONG, LISTING_KINDS.index(LISTING_LOOSER)),
                   (SportsMatch.airing == SPORTS_AIRING_REPLAY, LISTING_KINDS.index(LISTING_REPLAY)),
                   (db.func.julianday(SportsMatch.program_stop_time) > db.func.julianday(now),
                    LISTING_KINDS.index(LISTING_LATER)),
                   else_=LISTING_KINDS.index(LISTING_AIRED))


def on_lead(query):
    """`query` over SportsMatch joined to Channel as the ONE row each match's provider channel
    shows as, its lead carrier: for a reader that counts or names channels, where a channel is the
    provider channel (dev/changelog/2044). The fold keeps a visible row ahead of a hidden one, so
    `_offered()` on this row asks whether any row of the stream is offered. A match whose stream
    no account carries joins nothing."""
    return (query.join(ProviderChannel, ProviderChannel.id == SportsMatch.provider_channel_id)
            .join(Channel, Channel.id == ProviderChannel.lead_channel_id))


def left_off():
    """A match whose channel "Use PPV, event and team channels" leaves out, switched on or not, as
    a SQL expression over SportsMatch: the stream's lead row, which is the row it shows as, is in
    such a category. A guide match of a stream with Recording on in a merged channel is not: the
    person built that channel by hand, and a game is taken from the merged channel. A match read
    from a channel's name is always taken from the channel itself, so it has no such pass."""
    from .database import ChannelGroupMember
    lead, pc = db.aliased(Channel), db.aliased(ProviderChannel)
    event = (db.session.query(pc.id).join(lead, lead.id == pc.lead_channel_id)
             .filter(pc.id == SportsMatch.provider_channel_id, db.func.is_event_category(lead.category_name))
             .correlate(SportsMatch).exists())
    merged = (db.session.query(ChannelGroupMember.id)
              .filter(ChannelGroupMember.provider_channel_id == SportsMatch.provider_channel_id,
                      ChannelGroupMember.recording_enabled.is_(True))
              .correlate(SportsMatch).exists())
    return and_(event, or_(SportsMatch.kind != SPORTS_MATCH_KIND_GUIDE, ~merged))


def left_off_channel_ids(channel_ids) -> set:
    """The ones of `channel_ids`, rows their streams show as, that left_off() leaves out as a guide
    match while the switch is off; empty, with no query, while it is on. What code holding channels
    and no match asks: Record and a rule over the Programs search, and a start that moves off a full
    account."""
    from .database import ChannelGroupMember
    if event_channels.used_for_sports():
        return set()
    rows = {}
    for chunk in chunked(sorted(set(channel_ids)), 900):
        rows.update({cid: pc for cid, pc, category in db.session.query(
            Channel.id, Channel.provider_channel_id, Channel.category_name).filter(Channel.id.in_(chunk))
            if event_channels.is_event_category(category)})
    recorded = set()
    for chunk in chunked(sorted({pc for pc in rows.values() if pc is not None}), 900):
        recorded |= {pc for (pc,) in db.session.query(ChannelGroupMember.provider_channel_id).filter(
            ChannelGroupMember.provider_channel_id.in_(chunk), ChannelGroupMember.recording_enabled.is_(True))}
    return {cid for cid, pc in rows.items() if pc not in recorded}


def not_left_off():
    """The filter every reader that offers a game's channels puts beside _offered(). The matcher
    never asks it: a match is stored either way, so switching it on brings the channels back at
    once (dev/changelog/2372)."""
    return db.true() if event_channels.used_for_sports() else ~left_off()


def left_off_counts(event_ids: list, ended: bool = False) -> dict:
    """{event id: how many provider channels carry or name it and are left out by the switch}, for
    a page to say so, `ended` counting listings that are over too. Empty, with no query, while the
    switch is on."""
    if not event_ids or event_channels.used_for_sports():
        return {}
    out = {}
    for chunk in chunked(sorted(set(event_ids)), 900):
        out.update(on_lead(db.session.query(
            SportsMatch.event_id, db.func.count(db.distinct(SportsMatch.provider_channel_id))))
            .filter(SportsMatch.event_id.in_(chunk), SportsMatch.gone_since.is_(None),
                    SportsMatch.rejected_at.is_(None), SportsMatch.strength == SPORTS_MATCH_STRONG,
                    SportsMatch.airing != SPORTS_AIRING_REPLAY,
                    or_(ended, SportsMatch.program_stop_time.is_(None),
                        SportsMatch.program_stop_time > datetime.utcnow()),
                    _offered(), left_off())
            .group_by(SportsMatch.event_id).all())
    return out


def on_carriers(query, kept_off: bool = False):
    """`query` over SportsMatch joined to Channel as EVERY account's row of the stream each match
    is of: for a reader that needs the rows a game can be taken from. A row of a stream that
    is on none of the subscriptions is left out, and so is a row a one-copy answer keeps off
    the game (channel_avoids.one_copy_answer()); with `kept_off` those
    rows stay, for a caller that lists them itself. The one way a match becomes channel rows.
    Where a recording or a play of the game picks its carrier, the same answer is read as
    channel_avoids.kept_off_rows() (dev/changelog/2045)."""
    query = query.join(Channel, Channel.provider_channel_id == SportsMatch.provider_channel_id)
    # A stream none of the subscriptions lists is never opened, so no row of it is one a
    # game can be taken from (DESIGN-provider-lineups.md 4.2, dev/changelog/2047).
    query = query.filter(Channel.stream_carried.is_(True))
    return query if kept_off else query.filter(channel_avoids.one_copy_answer().is_(None))


def carrying_channel_ids(event_id: int, now: datetime = None) -> set:
    """The channel rows carrying the game `event_id`, as ids: each copy whose own listing carries it,
    so several rows can be one stream game_counts() counts once. What a group made from the game
    holds (dev/changelog/1879)."""
    return carrying_channels([event_id], now).get(event_id, set())


def carrying_channels(event_ids: list, now: datetime = None) -> dict:
    """{event id: the channel ids carrying it} in one query: each copy whose own listing carries it,
    so a caller counting them as game_counts() does folds them by duplicate_streams.stream_keys()
    first (dev/changelog/1879). A game nothing carries has no key."""
    if not event_ids:
        return {}
    out = {}
    for event_id, cid in (on_carriers(_live_matches().with_entities(SportsMatch.event_id, Channel.id))
                          .join(SportsEvent, SportsEvent.id == SportsMatch.event_id)
                          .filter(SportsMatch.event_id.in_(event_ids), _offered(), not_left_off(),
                                  _carrying(now or datetime.utcnow())).distinct()):
        out.setdefault(event_id, set()).add(cid)
    return out


def carried_at_start(event_ids: list) -> dict:
    """{event id: the channel ids that carried it at its start}: carrying_channels() read as of each
    game's own start (its guide start, else TheSportsDB's), ended listings included, for a game
    that started and that nothing carries now - the channels game_check.event_walk() checks for it
    then, as the league page counts them (dev/changelog/1899). A caller asks only for games that
    have started; a game nothing carried at its start has no key. One query."""
    if not event_ids:
        return {}
    began = db.func.coalesce(SportsEvent.guide_start, SportsEvent.start_at)
    out = {}
    for event_id, cid in (on_carriers(_live_matches().with_entities(SportsMatch.event_id, Channel.id))
                          .join(SportsEvent, SportsEvent.id == SportsMatch.event_id)
                          .filter(SportsMatch.event_id.in_(event_ids), _offered(), not_left_off(), _carrying(began)).distinct()):
        out.setdefault(event_id, set()).add(cid)
    return out


def carrying_ends(event_id: int, now: datetime = None) -> dict:
    """{channel id: the latest end among its listings carrying `event_id`}: carrying_channel_ids()
    with when each carrying listing ends, for a group made from the game, whose delete date starts
    at the latest of them (dev/changelog/1839). One query."""
    out = {}
    for cid, stop in (on_carriers(_live_matches().with_entities(Channel.id, SportsMatch.program_stop_time))
                      .join(SportsEvent, SportsEvent.id == SportsMatch.event_id)
                      .filter(SportsMatch.event_id == event_id, _offered(), not_left_off(),
                              _carrying(now or datetime.utcnow()))):
        if stop is not None and (cid not in out or stop > out[cid]):
            out[cid] = stop
        out.setdefault(cid, stop)
    return out


def game_counts(event_ids: list, now: datetime = None) -> dict:
    """{event id: {channels, carrying, carrying_first, kinds, first, replay, unknown, wrong}} in one
    query, over the listings still in the guide on channels not hidden. `channels`, `kinds` and the
    airings count only listings not marked a wrong match; `wrong` counts those that are, so a game
    whose every listing was marked still says so. A hide takes effect here at once: the matcher runs
    only after a sync, a guide import or a schedule update, and hiding is none of them.

    Every channel count counts provider channels, which is what a match is of: one stream on
    four accounts is one channel, and two streams of one name on one account are two
    (dev/changelog/1879). `channels` is every stream with a listing naming the game: weak
    matches, replays and other starts included. `carrying` is the streams Record, a rule and a
    game's health check take it from (_carrying()). `carrying_first` is those with a listing the
    guide marks the live airing. `kinds` is {LISTING_KINDS member: streams}, each stream under
    the first kind any of its copies' listings has, so the kinds add up to `channels` and
    `kinds['carrying']` is `carrying`: the listings dialog's sections, in the cell's own numbers
    (dev/changelog/1845). `first`, `replay` and `unknown` count listings. The page names every
    number, so none is left for a person to explain (dev/docs/BUGS.md 2026-12-01 @ 06:21:23 AM)."""
    if not event_ids:
        return {}
    now = now or datetime.utcnow()
    ok = SportsMatch.rejected_at.is_(None)

    def listings(airing):
        return db.func.sum(db.case(((ok & (SportsMatch.airing == airing)), 1), else_=0))
    # One row per (game, stream): the stream's best kind over its copies' listings not marked wrong
    # (NULL when every one is), then the game's sums over its streams.
    per_stream = (db.session.query(
        SportsMatch.event_id.label('event_id'),
        db.func.min(db.case((ok, _kind_rank(now)), else_=None)).label('rank'),
        db.func.max(db.case((ok & _carrying(now) & (SportsMatch.airing == SPORTS_AIRING_FIRST), 1),
                            else_=0)).label('carried_first'),
        listings(SPORTS_AIRING_FIRST).label('first'), listings(SPORTS_AIRING_REPLAY).label('replay'),
        listings(SPORTS_AIRING_UNKNOWN).label('unknown'),
        db.func.sum(db.case((ok, 0), else_=1)).label('wrong')))
    per_stream = (on_lead(per_stream)
        .join(SportsEvent, SportsEvent.id == SportsMatch.event_id)
        .filter(SportsMatch.event_id.in_(event_ids), SportsMatch.kind == SPORTS_MATCH_KIND_GUIDE,
                SportsMatch.gone_since.is_(None), _offered(), not_left_off())
        .group_by(SportsMatch.event_id, SportsMatch.provider_channel_id).subquery())

    def ranked(i):
        return db.func.sum(db.case((per_stream.c.rank == i, 1), else_=0))
    rows = (db.session.query(
        per_stream.c.event_id, db.func.count(per_stream.c.rank), db.func.sum(per_stream.c.carried_first),
        db.func.sum(per_stream.c.first), db.func.sum(per_stream.c.replay), db.func.sum(per_stream.c.unknown),
        db.func.sum(per_stream.c.wrong), *(ranked(i) for i in range(len(LISTING_KINDS))))
        .group_by(per_stream.c.event_id).all())
    out = {}
    for event_id, channels, carried_first, first, replay, unknown, wrong, *by_kind in rows:
        kinds = {k: int(n or 0) for k, n in zip(LISTING_KINDS, by_kind)}
        out[event_id] = {'channels': channels, 'carrying': kinds[LISTING_CARRYING],
                         'carrying_first': int(carried_first or 0), 'kinds': kinds,
                         'first': int(first or 0), 'replay': int(replay or 0),
                         'unknown': int(unknown or 0), 'wrong': int(wrong or 0)}
    return out


def _playable():
    """The guide matches a sports channel on the output feed may play from: a strong match still in
    the guide, not marked wrong, and not a listing the guide calls a replay. An unknown airing is
    doubt, which nothing skips (6.5)."""
    return _live_matches().filter(SportsMatch.strength == SPORTS_MATCH_STRONG,
                                  SportsMatch.airing != SPORTS_AIRING_REPLAY)


def strong_on_streams(provider_channel_ids, now: datetime) -> list:
    """[(provider channel id, kind, airing, listing start, SportsEvent, league name)] for every
    strong match these provider channels have, of either kind, still found and not marked wrong; a
    listing's only while it is not long over. A replay is among them, for the caller to tell apart
    by its `airing`. What a channel shows, so
    neither not_left_off() nor _offered() is asked (app/channel_events.py). One query."""
    ids = list(provider_channel_ids)
    if not ids:
        return []
    return (db.session.query(SportsMatch.provider_channel_id, SportsMatch.kind, SportsMatch.airing,
                             SportsMatch.program_start_time, SportsEvent, SportsLeague.name)
            .join(SportsEvent, SportsEvent.id == SportsMatch.event_id)
            .join(SportsLeague, SportsLeague.id == SportsEvent.league_id)
            .filter(in_ids(SportsMatch.provider_channel_id, ids), SportsMatch.strength == SPORTS_MATCH_STRONG,
                    SportsMatch.gone_since.is_(None), SportsMatch.rejected_at.is_(None),
                    or_(SportsMatch.program_stop_time.is_(None),
                        SportsMatch.program_stop_time > now - timedelta(days=1)))
            .order_by(SportsEvent.start_at, SportsEvent.id).all())


def _windows_query(event_ids: list):
    """Each playable listing of these events once per channel row that carries it: every
    account's row of the listing's stream (on_carriers())."""
    return (on_carriers(_playable().with_entities(SportsMatch.event_id, Channel.id, Channel.account_id,
                                                  SportsMatch.program_start_time, SportsMatch.program_stop_time))
            .filter(SportsMatch.event_id.in_(event_ids), _offered(), not_left_off()))


def _timed(event_ids: list, rows, now: datetime, rules) -> list:
    """[(event id, channel id, account id, start, stop, guide start)] for `rows`, each listing at
    the times its league's answer gives it (app/sports_times.py), and last the start the guide
    gives it: one listing may be two windows under Cover both. The events and their leagues are
    read in one query."""
    from .sports_times import Rules, event_windows
    rules = rules if rules is not None else Rules()
    events = {e.id: (e, tsdb_id) for e, tsdb_id in
              db.session.query(SportsEvent, SportsLeague.tsdb_id)
              .join(SportsLeague, SportsLeague.id == SportsEvent.league_id)
              .filter(SportsEvent.id.in_(event_ids)).all()}
    out = []
    # One listing is on every account's row of its stream, and a game's listings mostly share
    # their times: the windows are worked out once for each (game, start, stop) and each
    # league's answer read once, never once per row (dev/changelog/2097).
    league_rule, windows = {}, {}
    for event_id, channel_id, account_id, start, stop in rows:
        found = events.get(event_id)
        if found is None:
            continue
        key = (event_id, start, stop)
        if key not in windows:
            event, tsdb_id = found
            if tsdb_id not in league_rule:
                league_rule[tsdb_id] = rules.of(tsdb_id)
            windows[key] = event_windows(start, stop, event, league_rule[tsdb_id], now)
        for begin, end in windows[key]:
            out.append((event_id, channel_id, account_id, begin, end, start))
    return out


def airing_now(event_ids: list, now: datetime, before: timedelta = timedelta(0),
               after: timedelta = timedelta(0), rules=None, listed=False) -> list:
    """[(event id, channel id, program start, program stop)] for each listing of these events on a
    visible channel that is within reach of `now`: it starts no more than `before` from now and
    ended no more than `after` ago. With both at zero that is the listings on at `now`. Each listing
    counts at the times its league's answer gives it (app/sports_times.py), which can move it by up
    to the matcher's WINDOW, so the query reaches that much further and the times are checked
    after. With `listed`, each tuple also ends with the listing's own start in the guide, which is
    how a play names the listings it holds (auto_rules.game_sources()). Two queries
    (app/sports_feed.py decides which of them a play takes)."""
    if not event_ids:
        return []
    rows = (_windows_query(event_ids)
            .filter(SportsMatch.program_start_time <= now + before + WINDOW,
                    SportsMatch.program_stop_time > now - after - WINDOW).distinct().all())
    out = []
    for event_id, channel_id, _account, start, stop, listed_at in _timed(event_ids, rows, now, rules):
        if start is not None and stop is not None and start <= now + before and stop > now - after:
            out.append((event_id, channel_id, start, stop) + ((listed_at,) if listed else ()))
    return list(dict.fromkeys(out))


def listing_windows(event_ids: list, now: datetime, rules=None) -> dict:
    """{event id: [(channel id, account id, program start, program stop, guide start)]} over the
    listings a sports channel may play from, on visible channels, each at the times its league's
    answer gives it (app/sports_times.py), and last the start the guide gives the listing, which is
    what says whether it is the game's own listing (sports_feed.with_the_game). Two queries
    (app/sports_feed.py). `rules` is a sports_times.Rules the caller already holds, else one is read."""
    out = {}
    if not event_ids:
        return out
    for event_id, channel_id, account_id, start, stop, listed in _timed(event_ids, _windows_query(event_ids).all(),
                                                                        now, rules):
        out.setdefault(event_id, []).append((channel_id, account_id, start, stop, listed))
    return out


#: How far past a listing's start a group member's own guide is read for what it shows then:
#: two guides can list one game a few minutes apart (dev/changelog/1690).
MEMBER_LOOK_AHEAD = timedelta(minutes=15)


@dataclass
class GameMembers:
    """Which members of a channel group may carry one game at one listing (members_for_game()).
    `keep` is the members whose own guide shows the game, or says nothing against it; `carry`
    is those of them whose guide shows it, the ones to try first; `other` is {member id: what
    its guide shows instead}, the members left out."""
    keep: frozenset
    carry: frozenset
    other: dict


def members_for_game(member_ids, event_id: int, start: datetime, key: str, judged_ids=None) -> GameMembers:
    """The members of a group, `member_ids`, that may carry the game `event_id` for a listing of
    it starting at `start` with title key `key`. A group holds copies of one channel, but a group
    of local stations shows each city's own game in a regional window: of 210 CBS stations, 155
    showed one NFL game and 26 another at the same hour (dev/changelog/1690). So a member is left
    out only when its own guide, from `start` to MEMBER_LOOK_AHEAD past it, says something else
    is on: a listing matched to another game and not this one, or an unmatched listing under
    another title. A listing matched to this game keeps it; so does an unmatched listing under
    the same title, which cannot be told apart, and no listing at all, as for a copy with no
    guide. A member whose guide shows the game goes ahead of one that cannot be told apart
    (`carry`): a station with no guide may be showing the other game. The one answer for a
    sports channel's play (auto_rules.game_sources()) and a group recording of a game
    (recorder.game_members()). Three queries at most.

    A member with no guide is a guess, not a copy, once the group is plainly regional for this
    game: when every member in `judged_ids` (default every member; the game's sources pass the
    members with Recording on, the ones a recording or a play could take) that has a guide shows
    something else then, and at least one has, the members with no guide are left out too
    (dev/changelog/2187). A stray guideless member of an NBC group was checked for a hockey game
    no member with Recording on carried."""
    ids = sorted(set(member_ids))
    if not ids:
        return GameMembers(frozenset(), frozenset(), {})
    # A member's guide and its matches are its provider channel's: both are asked of the stream
    # and answered per member row.
    entries = (db.session.query(Channel.id, EPGEntry.start_time, EPGEntry.title)
               .join(EPGEntry, EPGEntry.provider_channel_id == Channel.provider_channel_id)
               .filter(Channel.id.in_(ids), EPGEntry.start_time < start + MEMBER_LOOK_AHEAD,
                       EPGEntry.stop_time > start).all())
    if not entries:
        return GameMembers(frozenset(ids), frozenset(), {})
    judged = set(ids) if judged_ids is None else set(judged_ids) & set(ids)
    member = db.aliased(Channel)
    matched = {}
    for channel_id, at, matched_event in (_live_matches().with_entities(
            member.id, SportsMatch.program_start_time, SportsMatch.event_id)
            .join(member, member.provider_channel_id == SportsMatch.provider_channel_id)
            .filter(member.id.in_(sorted({e[0] for e in entries})),
                    SportsMatch.program_start_time.in_(sorted({e[1] for e in entries})))):
        matched.setdefault((channel_id, at), set()).add(matched_event)
    by_channel = {}
    for channel_id, at, title in sorted(entries, key=lambda e: e[1]):
        by_channel.setdefault(channel_id, []).append((matched.get((channel_id, at), set()), title))
    other_events, other, carry = set(), {}, set()
    for channel_id, listings in by_channel.items():
        if any(event_id in events for events, _title in listings):
            carry.add(channel_id)
            continue
        events = next((events for events, _title in listings if events), None)
        if events:
            other[channel_id] = min(events)
            other_events.add(min(events))
        elif not any(title_key(title) == key for _events, title in listings):
            other[channel_id] = listings[0][1] or 'another program'
    if other_events:
        from .sports_data import event_game_name
        names = {e.id: event_game_name(e) for e in SportsEvent.query.filter(SportsEvent.id.in_(sorted(other_events)))}
        other = {cid: names.get(what, 'another game') if isinstance(what, int) else what
                 for cid, what in other.items()}
    with_guide = judged & set(by_channel)
    if with_guide and with_guide <= set(other):
        for cid in ids:
            if cid not in by_channel:
                other[cid] = 'no guide, while every other channel of the merged channel shows something else'
    return GameMembers(frozenset(i for i in ids if i not in other), frozenset(carry), other)


def recording_game(rec):
    """The SportsEvent the listing a recording was made from is matched to - its
    `source_provider_channel_id` at its `program_start_time` - or None: no source (a recording
    made without a listing, or before migration 144), no live guide match there, or a listing
    matched to more than one game, which says nothing about which one this is. One query, two
    with a game."""
    if rec.source_provider_channel_id is None or rec.program_start_time is None:
        return None
    events = {e for (e,) in _live_matches().with_entities(SportsMatch.event_id).filter(
        SportsMatch.provider_channel_id == rec.source_provider_channel_id,
        SportsMatch.program_start_time == rec.program_start_time)}
    return db.session.get(SportsEvent, events.pop()) if len(events) == 1 else None


def listing_games(provider_channel_ids, starts) -> dict:
    """{(provider channel id, listing start): event id} for the guide listings of these streams
    at these starts, each matched to one game and not rejected; a listing of two games says
    nothing about which. One query per 500 streams."""
    found = {}
    for chunk in chunked(sorted(set(provider_channel_ids)), 500):
        for pc, start, event_id in _live_matches().with_entities(
                SportsMatch.provider_channel_id, SportsMatch.program_start_time, SportsMatch.event_id).filter(
                SportsMatch.provider_channel_id.in_(chunk),
                SportsMatch.program_start_time >= min(starts), SportsMatch.program_start_time <= max(starts)):
            found.setdefault((pc, start), set()).add(event_id)
    return {key: next(iter(events)) for key, events in found.items() if len(events) == 1}


def recording_event(rec):
    """The SportsEvent a recording is of, live or a replay of it, or None: the listing it was
    made from (recording_game()), else the event its snapshot names (recording_sports), unless
    a person removed that snapshot. What an answer about one account's copy of a channel is
    asked with (recording_copies.kept_off_for()): the copy is the same whenever the game is
    shown, where recording_live_game() is for what else carries the game at this moment. A
    recording with no listing and no snapshot costs one query."""
    from .database import RecordingSports
    event = recording_game(rec)
    if event is not None:
        return event
    # A recording still being planned has no id, and so no snapshot.
    snap = db.session.get(RecordingSports, rec.id) if rec.id is not None else None
    if snap is None or snap.removed_at is not None:
        return None
    return SportsEvent.query.filter_by(tsdb_id=snap.tsdb_event_id).first()


def recording_live_game(rec):
    """The SportsEvent a recording is of when what it records is the game as it is played, or
    None. Read from the listing it was made from (recording_game()), else from the event its
    snapshot names (recording_sports), which is how a recording made from a channel's name is
    known. A snapshot a person removed is None, and so is a replay: it shows the game at another
    time, so no channel carrying the game live is a copy of it (recorder.game_failover_channels(),
    dev/changelog/1793). Four queries at most."""
    from .database import RecordingSports
    snap = db.session.get(RecordingSports, rec.id)
    if snap is not None and (snap.removed_at is not None or snap.airing == SPORTS_AIRING_REPLAY):
        return None
    event = recording_game(rec)
    if event is None:
        return (SportsEvent.query.filter_by(tsdb_id=snap.tsdb_event_id).first()
                if snap is not None else None)
    if snap is None and _live_matches().filter(
            SportsMatch.provider_channel_id == rec.source_provider_channel_id,
            SportsMatch.program_start_time == rec.program_start_time,
            SportsMatch.airing == SPORTS_AIRING_REPLAY).first() is not None:
        return None
    return event


#: What the listings dialog calls each airing. Every value of the vocabulary is named here.
AIRING_LABELS = {SPORTS_AIRING_FIRST: 'Live', SPORTS_AIRING_REPLAY: 'Replay', SPORTS_AIRING_UNKNOWN: 'Not known'}
#: The badge an event channel's row carries for its airing. An unknown airing gets none: a name that
#: says nothing about it is the common case, and a badge on most rows saying so is noise.
NAME_AIRING_BADGES = {SPORTS_AIRING_FIRST: ('b-done', 'Live'), SPORTS_AIRING_REPLAY: ('b-abort', 'Replay'),
                      SPORTS_AIRING_UNKNOWN: None}


def name_counts(event_ids: list) -> dict:
    """{event id: {channels, live, wrong, teams, teams_wrong}} for the event channels naming each event,
    and apart from them the team channels that may have it (_match_team_channels()), in one grouped
    query, counted in provider streams as game_counts() counts (dev/changelog/1879). `channels`
    leaves out a stream whose every copy is marked a wrong match and `wrong` counts those; `live`
    is those of `channels` with a copy whose name does not say replay: a channel set up for one
    game is almost always live, so only a name saying otherwise keeps "Live" off the count
    (dev/changelog/1845). Kept apart from game_counts(), which every guide reader shares: a name
    match has no listing."""
    if not event_ids:
        return {}
    ok = SportsMatch.rejected_at.is_(None)
    per_stream = (db.session.query(
        SportsMatch.event_id.label('event_id'), db.func.max(db.case((ok, 1), else_=0)).label('kept'),
        db.func.max(db.case((ok & (SportsMatch.airing != SPORTS_AIRING_REPLAY), 1), else_=0)).label('live'),
        SportsMatch.kind.label('kind')))
    per_stream = (on_lead(per_stream)
        .filter(SportsMatch.event_id.in_(event_ids),
                SportsMatch.kind.in_((SPORTS_MATCH_KIND_CHANNEL_NAME, SPORTS_MATCH_KIND_TEAM_CHANNEL)),
                SportsMatch.gone_since.is_(None), _offered(), not_left_off())
        .group_by(SportsMatch.event_id, SportsMatch.provider_channel_id, SportsMatch.kind).subquery())
    rows = (db.session.query(per_stream.c.event_id, per_stream.c.kind, db.func.sum(per_stream.c.kept),
                             db.func.sum(per_stream.c.live), db.func.sum(1 - per_stream.c.kept))
            .group_by(per_stream.c.event_id, per_stream.c.kind).all())
    out = {}
    for event_id, kind, kept, live, wrong in rows:
        n = out.setdefault(event_id, {'channels': 0, 'live': 0, 'wrong': 0, 'teams': 0, 'teams_wrong': 0})
        if kind == SPORTS_MATCH_KIND_TEAM_CHANNEL:
            n.update(teams=int(kept or 0), teams_wrong=int(wrong or 0))
        else:
            n.update(channels=int(kept or 0), live=int(live or 0), wrong=int(wrong or 0))
    return out


#: provider_counts()'s line for the matches read from a channel's name, which have no guide listing.
LINE_NAMES = 'names'
#: Its line for a guide match whose listing is no longer in the guide: one a run has not marked gone
#: yet, or one that had already aired when its listing left, which a run never marks gone.
LINE_UNLISTED = 'unlisted'
#: Its line for a guide match on a listing stored with no source: one imported before guide sources
#: existed (DESIGN-epg-sources.md 4).
LINE_NO_SOURCE = 'no_source'


def provider_counts(event_ids: list) -> list:
    """Where the games `event_ids` were found, by provider and then by guide source: the Matches by
    provider card on the Sports page and a league's page. A provider is an account's Provider, or
    the account itself when it is on none, and every one with an account is listed, one that found
    nothing included, so a provider with no match says so rather than going missing.

    Each is {'name', 'accounts' (names), 'events', 'channels', 'lines'}, and each line
    {'key', 'name', 'events', 'channels'}: a guide source by its id, LINE_NAMES for the matches read
    from a channel's name, LINE_UNLISTED for a guide match whose listing is no longer in the guide,
    LINE_NO_SOURCE for one on a listing stored with no source. A guide match's source is the source
    of the listing it was made on (EPGEntry.source_id), found by provider channel and stop time on
    ix_epg_entries_provider_channel_stop: the start is compared as text joined to nothing, so the planner
    can never take ix_epg_entries_start_stop instead, which holds every channel's listing of the
    slot and read them all for each match (12.7 s against 4 ms on 480,000 listings). The
    matches counted are game_counts()' and name_counts()' event channels together, no team channel: not gone, not marked wrong, on
    a channel not hidden, counted for every account that carries the match's stream. Channels are
    provider channels, so one stream on four accounts of a provider is one channel; a stream counts on each line it was found on, so the
    lines can add up to more than their provider. Providers by name, then each one's sources by
    name, then the no-source, unlisted and names lines. Three small queries, and two per 900 games,
    one per kind of match so each reads its own index of sports_matches."""
    from .database import EpgSource, Provider
    providers = dict(db.session.query(Provider.id, Provider.name).all())
    group_of, groups = {}, {}
    for aid, name, pid in db.session.query(Account.id, Account.name, Account.provider_id).order_by(Account.name):
        key = ('provider', pid) if pid in providers else ('account', aid)
        group_of[aid] = key
        group = groups.setdefault(key, {'name': providers[pid] if key[0] == 'provider' else name,
                                        'accounts': [], 'events': set(), 'channels': set(), 'lines': {}})
        group['accounts'].append(name)
    # NULL when no listing is left, 0 when the listing has no source.
    source = (db.session.query(db.func.max(db.func.coalesce(EPGEntry.source_id, 0)))
              .filter(EPGEntry.provider_channel_id == SportsMatch.provider_channel_id,
                      # Inside the match's times, not at its exact end: a match on a listing a guide
                      # split in two ends with the second piece (_join_split()). Bounded on both
                      # sides so the read stays a seek on the channel's stop index.
                      EPGEntry.stop_time > SportsMatch.program_start_time,
                      EPGEntry.stop_time <= SportsMatch.program_stop_time,
                      EPGEntry.start_time.op('||')('') == SportsMatch.program_start_time)
              .correlate(SportsMatch).scalar_subquery())
    for chunk in chunked(sorted(set(event_ids)), 900):
        for kind, which in ((SPORTS_MATCH_KIND_GUIDE, source), (SPORTS_MATCH_KIND_CHANNEL_NAME, db.null())):
            rows = (on_carriers(db.session.query(SportsMatch.event_id, Channel.account_id,
                                                 SportsMatch.provider_channel_id, which))
                    .filter(SportsMatch.event_id.in_(chunk), SportsMatch.kind == kind,
                            SportsMatch.gone_since.is_(None), SportsMatch.rejected_at.is_(None), _offered(), not_left_off()))
            for event_id, account_id, stream, source_id in rows:
                group = groups.get(group_of.get(account_id))
                if group is None:
                    continue
                if kind == SPORTS_MATCH_KIND_CHANNEL_NAME:
                    line = LINE_NAMES
                elif source_id is None:
                    line = LINE_UNLISTED
                elif source_id == 0:
                    line = LINE_NO_SOURCE
                else:
                    line = source_id
                _count_line(group, line, event_id, stream)
    ids = sorted({k for g in groups.values() for k in g['lines'] if isinstance(k, int)})
    names = dict(db.session.query(EpgSource.id, EpgSource.name).filter(EpgSource.id.in_(ids)).all()) if ids else {}
    order = {LINE_NO_SOURCE: 1, LINE_UNLISTED: 2, LINE_NAMES: 3}
    out = []
    for group in sorted(groups.values(), key=lambda g: g['name'].casefold()):
        lines = [{'key': k, 'name': names.get(k, f'Guide source {k}') if isinstance(k, int) else '',
                  'events': len(ev), 'channels': len(ch)} for k, (ev, ch) in group['lines'].items()]
        lines.sort(key=lambda ln: (order.get(ln['key'], 0), ln['name'].casefold()))
        out.append({'name': group['name'], 'accounts': group['accounts'], 'events': len(group['events']),
                    'channels': len(group['channels']), 'lines': lines})
    return out


def _count_line(group: dict, line, event_id: int, stream: int):
    group['events'].add(event_id)
    group['channels'].add(stream)
    got = group['lines'].setdefault(line, (set(), set()))
    got[0].add(event_id)
    got[1].add(stream)


def _name_why(reason: str) -> str:
    """The stored reason without its opening "Read from the channel's name..." clause: the dialog says
    that once, above the list. The stored reason keeps it, since other surfaces show it alone."""
    lead = f'{_NAME_PREFIX}: '
    rest = (reason or '')[len(lead):] if (reason or '').startswith(lead) else (reason or '')
    return rest[:1].upper() + rest[1:]


# The account columns the listings dialog draws beside each channel (its pill), then which stream
# the channel is and whether it is a copy the duplicate fold hides, read in the same query.
_ACCOUNT_COLS = (Account.id, Account.name, Account.color)
_STREAM_COLS = (SportsMatch.provider_channel_id, Channel.is_duplicate_loser, Channel.id)


@dataclass
class _Copy:
    """One channel row of a stream in the listings dialog, with the listing it is read by there."""
    match: object
    name: str
    category: str
    account: dict
    stream: int
    loser: bool
    # The row itself: a match is kept once per provider channel and every account's row of it
    # is a copy (on_carriers()).
    channel_id: int
    # The one-copy answer keeping this row off the game while the match itself stands
    # (channel_avoids.one_copy_answer()), and when it was given; None for a row nothing keeps off.
    kept_off_by: int | None = None
    kept_off_at: datetime | None = None

    @property
    def removed(self) -> bool:
        return self.match.rejected_at is not None or self.kept_off_by is not None

    @property
    def avoid_id(self):
        return self.match.avoid_id if self.match.rejected_at is not None else self.kept_off_by

    @property
    def removed_at(self):
        return self.match.rejected_at if self.match.rejected_at is not None else self.kept_off_at


def _copy(m, name, category, acct_id, acct_name, acct_color, stream, loser, channel_id, kept_off_by=None) -> _Copy:
    return _Copy(m, name, category or '', {'id': acct_id, 'name': acct_name, 'color': acct_color}, stream,
                 bool(loser), channel_id, kept_off_by)


def _date_kept_off(copies: list) -> None:
    """Fill in when each one-copy answer on these copies was given. One query, none without one."""
    from .database import ChannelAvoid
    ids = sorted({c.kept_off_by for c in copies if c.kept_off_by is not None})
    if not ids:
        return
    at = dict(db.session.query(ChannelAvoid.id, ChannelAvoid.created_at).filter(ChannelAvoid.id.in_(ids)).all())
    for c in copies:
        c.kept_off_at = at.get(c.kept_off_by) or datetime.utcnow()


def _stream_row(copies: list, lead_match=None) -> dict:
    """One provider stream as a row of the listings dialog (dev/changelog/1879): named by its lead
    copy - the one the duplicate fold keeps when it is here, else the one whose listing placed the
    row, else the first - with one entry in `copies` per account carrying it, each naming that
    account's channel row (the lowest id when an account has two rows of one stream, with how many
    in `rows`). `channel_id`, `name`, `category` and `account` are the lead copy's."""
    kept = [c for c in copies if not c.loser]
    placed = [c for c in copies if lead_match is not None and c.match is lead_match]
    lead = (kept or placed or copies)[0]
    by_account = {}
    for c in sorted(copies, key=lambda c: c.channel_id):
        entry = by_account.get(c.account['id'])
        if entry is None:
            by_account[c.account['id']] = {'channel_id': c.channel_id, 'account': dict(c.account),
                                           'rows': {c.channel_id}}
        else:
            entry['rows'].add(c.channel_id)
    lead_acct = lead.account['id']
    accounts = sorted(by_account.values(),
                      key=lambda e: (e['account']['id'] != lead_acct, (e['account']['name'] or '').lower()))
    for e in accounts:
        e['rows'] = len(e['rows'])
    return {'id': lead.match.id, 'channel_id': lead.channel_id, 'name': lead.name,
            'category': lead.category, 'account': dict(lead.account), 'copies': accounts,
            'match_ids': list(dict.fromkeys(c.match.id for c in copies))}


def name_rows(event_id: int) -> list:
    """The event channels naming one event, and the team channels that may have it (`team`), as the
    listings dialog lists them: still named, on a channel
    not hidden, strong before weak, then by name, then the removed ones flagged `wrong`, newest
    first. One row per provider stream (dev/changelog/1879), with every account carrying it, and a
    removed one per answer that took it off (_removed_rows, dev/changelog/1889): a row a one-copy
    answer keeps off is listed there by itself while the stream's other rows stay. One query, two
    with such an answer, whatever the size."""
    rows = (on_carriers(db.session.query(SportsMatch, Channel.name, Channel.category_name, *_ACCOUNT_COLS,
                                         *_STREAM_COLS, channel_avoids.one_copy_answer()), kept_off=True)
            .join(Account, Account.id == Channel.account_id)
            .filter(SportsMatch.event_id == event_id,
                    SportsMatch.kind.in_((SPORTS_MATCH_KIND_CHANNEL_NAME, SPORTS_MATCH_KIND_TEAM_CHANNEL)),
                    SportsMatch.gone_since.is_(None), _offered(), not_left_off())
            .order_by(db.case((SportsMatch.strength == SPORTS_MATCH_WEAK, 1), else_=0), Channel.name).all())
    by_stream, marked = {}, []
    for m, *rest in rows:
        c = _copy(m, *rest)
        if c.removed:
            marked.append(c)
        else:
            by_stream.setdefault(c.stream, []).append(c)
    _date_kept_off(marked)
    out = []
    for copies in by_stream.values():
        row = _stream_row(copies)
        lead = next(c.match for c in copies if c.match.id == row['id'])
        row.update({'why': _name_why(lead.reason), 'badge': NAME_AIRING_BADGES[lead.airing], 'wrong': False,
                    'team': lead.kind == SPORTS_MATCH_KIND_TEAM_CHANNEL})
        out.append(row)
    for row in _removed_rows(marked, get_display_tz(), is_24h()):
        row.update({'why': '', 'badge': None, 'wrong': True, 'team': False})
        out.append(row)
    return out


def _removed_rows(copies: list, tz, h24: bool) -> list:
    """The listings a person took off a game, as its Removed section lists them: one row per
    provider stream and per answer that took it off (`answer_id`, None for a Wrong match made
    before answers were kept), newest first, each with every listing of every copy it names in
    `match_ids` and when it was first marked (`marked_at`). The route fills in the answer itself
    (channel_avoids.answers_view())."""
    by = defaultdict(list)
    for c in copies:
        by[(c.stream, c.avoid_id)].append(c)
    out = []
    for (_stream, avoid_id), own in by.items():
        row = _stream_row(own, lead_match=own[0].match)
        first = min(c.removed_at for c in own)
        row.update({'answer_id': avoid_id, 'marked': first,
                    'marked_at': format_local(first, 'day_datetime', tz=tz, h24=h24)})
        out.append(row)
    out.sort(key=lambda r: (r['marked'], r['id']), reverse=True)
    for r in out:
        del r['marked']
    return out


def _also_words(kind: str, airing: str, when: str, title: str = '') -> str:
    """One more listing of a channel already placed, as its row names it: "at 9:30 PM", "as a replay
    at 11:00 PM", "as a looser match at 7:00 PM", each with its own title when it is worded unlike
    the listing the row is placed by ("at 7:55 PM as "Live PFL Gulls @ Bears"")."""
    named = f' as "{title}"' if title else ''
    if kind == LISTING_LOOSER:
        return f'as a looser match at {when}{named}'
    if airing == SPORTS_AIRING_REPLAY:
        return f'as a replay at {when}{named}'
    return f'at {when}{named}'


def listing_sections(event_id: int, tz, h24: bool, now: datetime = None) -> dict:
    """An event's guide matches as the listings dialog shows them (dev/changelog/1845):
    {sections: {kind: [group]}, counts: {kind: channels}, every, removed: [row], removed_every}. A row is a
    provider stream, with every account carrying it (dev/changelog/1879), so the numbers are
    game_counts()' own. Each stream not marked wrong is placed once, under the first of
    LISTING_KINDS any of its copies' listings has (the earliest such listing), with its other
    listings named on its row (`also`), so `counts` is game_counts()'s `kinds` and the sections
    add up to `every`. A group is one way a listing is worded, aired and started, holding the
    streams placed by a listing of its kind; `removed` lists the listings a person took off the
    game, a row per stream and per answer (_removed_rows, dev/changelog/1889). A group's
    `match_ids` are every listing of its wording not rejected, a stream's placed elsewhere
    included, and a row's `match_ids` are every listing of every copy it names. Rows gone from the guide and rows on a hidden channel are left out. One query,
    whatever the size."""
    from .fmt_utils import join_labels
    now = now or datetime.utcnow()
    rows = (on_carriers(db.session.query(SportsMatch, _kind_rank(now), Channel.name, Channel.category_name,
                                         *_ACCOUNT_COLS, *_STREAM_COLS, channel_avoids.one_copy_answer()),
                        kept_off=True)
            .join(Account, Account.id == Channel.account_id)
            .join(SportsEvent, SportsEvent.id == SportsMatch.event_id)
            .filter(SportsMatch.event_id == event_id, SportsMatch.kind == SPORTS_MATCH_KIND_GUIDE,
                    SportsMatch.gone_since.is_(None), _offered(), not_left_off())
            .order_by(SportsMatch.program_start_time, Channel.name).all())
    ok, marked = [], []
    for m, rank, *rest in rows:
        c = _copy(m, *rest)
        (marked if c.removed else ok).append((LISTING_KINDS[rank], c))
    _date_kept_off([c for _kind, c in marked])
    by_stream = defaultdict(list)
    for kind, c in ok:
        by_stream[c.stream].append((kind, c))
    best = {key: min(own, key=lambda r: (LISTING_KINDS.index(r[0]), r[1].match.program_start_time))
            for key, own in by_stream.items()}
    when = {}

    def clock(at):
        if at not in when:
            when[at] = format_local(at, 'clock', tz=tz, h24=h24)
        return when[at]

    def wording(m):
        return m.program_title, m.program_sub_title, m.airing, m.program_start_time
    by_wording = defaultdict(list)
    for _kind, c in ok:
        # Once per listing: every copy of a stream names the same match.
        if c.match.id not in by_wording[wording(c.match)]:
            by_wording[wording(c.match)].append(c.match.id)

    def group_of(groups, m, kind):
        key = (kind,) + wording(m)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {'title': m.program_title or '', 'sub': m.program_sub_title or '', 'airing': m.airing,
                               'airing_label': AIRING_LABELS[m.airing], 'kind': kind,
                               'start': m.program_start_time, 'when': clock(m.program_start_time),
                               'reason': m.reason, 'channels': [],
                               'match_ids': by_wording.get(wording(m)) or []}
        return g

    groups = {}
    for kind, c in ok:
        lead_kind, lead = best[c.stream]
        if lead is not c:
            continue
        m = lead.match
        own = by_stream[c.stream]
        # The stream's other listings, each named once however many copies carry it.
        seen, words = {(kind,) + wording(m)}, []
        for k, o in own:
            w = (k,) + wording(o.match)
            if w in seen:
                continue
            seen.add(w)
            words.append(_also_words(k, o.match.airing, clock(o.match.program_start_time),
                                     o.match.program_title if (o.match.program_title, o.match.program_sub_title) !=
                                     (m.program_title, m.program_sub_title) else ''))
        row = _stream_row([o for _k, o in own], lead_match=m)
        row['also'] = f'Also listed {join_labels(words)}' if words else ''
        group_of(groups, m, lead_kind)['channels'].append(row)
    removed = _removed_rows([c for _k, c in marked], tz, h24)

    def ordered(gs):
        out = sorted(gs, key=lambda g: (-len(g['channels']), g['start']))
        for g in out:
            g['start'] = g['start'].isoformat()
        return out
    sections = {k: ordered([g for g in groups.values() if g['kind'] == k]) for k in LISTING_KINDS}
    counts = {k: sum(len(g['channels']) for g in sections[k]) for k in LISTING_KINDS}
    return {'sections': sections, 'counts': counts, 'every': len(best), 'removed': removed,
            'removed_every': len({c.stream for _k, c in marked})}


def skipped_listings(event_id: int, tz, h24: bool, skip_rules=None, one: str = None) -> list:
    """The listings dialog's Skipped section (dev/changelog/1634): the listings that name the event's
    league where it could be on, and for a game both its teams, that a word or a length kept out,
    each with every reason. A race's are of its own kind, a race's listings for a race and a
    session's for that session, in its day's band. Worked out when the dialog opens, never stored:
    a change to the words shows the next time it opens. `one` is what the page calls the event
    (sports_view.event_noun), for the reason's words. A few queries, whatever the guide's size."""
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return []
    league = db.session.get(SportsLeague, event.league_id)
    leagues = SportsLeague.query.all()
    lt = _league_text(league, [o for o in leagues if o.id != league.id], SportsLeagueCategory.query.all(),
                      skip_rules or sports_skips.SkipRules())
    sk = lt.skips
    matchup = bool(event.home_team_id or event.away_team_id)
    if matchup:
        _load_teams(lt, [event])
        home, away = lt.teams.get(event.home_team_id), lt.teams.get(event.away_team_id)
        if home is None or away is None:
            return []
        lo, hi = _anchor(event) - WINDOW, _anchor(event) + WINDOW
        kind, wanted = sports_skips.KIND_GAME, None
    else:
        lo, hi = _band(event) if event.local_date is not None else (_anchor(event) - WINDOW, _anchor(event) + WINDOW)
        kind, wanted = sports_skips.KIND_RACE, event_session(event).kind
    groups = {}
    for row in _candidate_rows(lt, lo, hi):
        if lt.evidence(row.text, row.category) is None:
            continue
        if matchup:
            if _team_in(row.text, home, lt) is None or _team_in(row.text, away, lt) is None:
                opening = _opening_teams(lt, row)
                if opening is None or _teams_in_opening(opening, home, away, lt)[0] is None:
                    continue
            length = sports_skips.LENGTH_GAME
        else:
            said_kind = session_of(row.text).kind
            if said_kind != wanted:
                continue
            length = sports_skips.LENGTH_RACE if said_kind == SESSION_RACE else sports_skips.LENGTH_SESSION
        minutes = round(row.minutes)
        why = sports_skips.reason(sk, sk.said(kind, row.text), minutes, length, one or kind)
        if not why:
            continue
        g = groups.setdefault((row.title, row.sub_title, row.start), {
            'title': row.title or '', 'sub': row.sub_title or '', 'start': row.start,
            'when': format_local(row.start, 'clock', tz=tz, h24=h24), 'why': why, 'channels': set()})
        # Counted in provider streams, as every other count of the dialog is (dev/changelog/1879).
        g['channels'].add(row.voter)
    for g in groups.values():
        g['channels'] = len(g['channels'])
    out = sorted(groups.values(), key=lambda g: (g['start'], -g['channels'], g['title']))
    for g in out:
        g['start'] = g['start'].isoformat()
    return out


def mark_wrong(event_id: int, match_ids: list, wrong: bool):
    """A person says these listings are not this event, or takes that back, then the event is matched
    again: a wrong match takes no part in the guide's start, the first airing or the trust measurement,
    so those can change. Returns how many rows changed, or None when the event is gone."""
    from .scheduler import queue_sports_match
    changed = _write_wrong(event_id, match_ids, wrong)
    if changed:
        queue_sports_match(reason='a listing was marked a wrong match' if wrong else 'a wrong match was undone')
    return changed


@retry_on_locked()
def _write_wrong(event_id: int, match_ids: list, wrong: bool):
    """Only rows of this event move. A person's answer is the only thing that writes rejected_at:
    this one directly, or a standing answer (app/channel_avoids.py) the matcher applies to the
    listings it covers, and the matcher keeps it through every later run (design 9). Undoing here
    clears only a row no answer marked (avoid_id NULL, a Wrong match from before answers were
    kept): an answer's rows come back through the answer's own Undo, channel_avoids.undo()."""
    if db.session.get(SportsEvent, event_id) is None:
        db.session.rollback()
        return None
    now = datetime.utcnow()
    changed = 0
    for m in SportsMatch.query.filter(SportsMatch.event_id == event_id, SportsMatch.id.in_(match_ids or [])).all():
        if wrong and m.rejected_at is None:
            m.rejected_at = now
            changed += 1
        elif not wrong and m.rejected_at is not None and m.avoid_id is None:
            m.rejected_at = None
            changed += 1
    db.session.commit()
    return changed


def clean_terms(terms) -> list:
    """A league's names as a person typed them: trimmed, blank and repeated ones (ignoring case)
    dropped. Raises ValueError for none, since a league with no name could never match."""
    out, seen = [], set()
    for t in terms or []:
        t = ' '.join(str(t).split())[:120]
        if t and normalize(t) and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    if not out:
        raise ValueError('A league needs at least one name, or no listing could ever match it.')
    return out


@retry_on_locked()
def _write_terms(league_id: int, terms: list) -> bool:
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        db.session.rollback()
        return False
    league.match_terms = json.dumps(terms)
    db.session.commit()
    return True


def set_terms(league_id: int, terms) -> list:
    """Save a league's names and match again. Returns what was saved, or None when the league is gone."""
    from .scheduler import queue_sports_match
    cleaned = clean_terms(terms)
    if not _write_terms(league_id, cleaned):
        return None
    queue_sports_match(reason='a league\'s names changed')
    return cleaned


#: The most names a person may add to one team.
TEAM_NAMES_MAX = 20


def clean_team_names(names) -> list:
    """A team's added names as a person typed them: trimmed, blank and repeated ones (ignoring
    case) dropped. None is allowed, since TheSportsDB's own names still stand."""
    out, seen = [], set()
    for n in names or []:
        n = ' '.join(str(n).split())[:120]
        if n and normalize(n) and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    if len(out) > TEAM_NAMES_MAX:
        raise ValueError(f'A team can have at most {TEAM_NAMES_MAX} added names.')
    return out


@retry_on_locked()
def _write_team_names(tsdb_id: int, names: list) -> bool:
    team = SportsTeam.query.filter_by(tsdb_id=tsdb_id).first()
    if team is None:
        db.session.rollback()
        return False
    team.own_names = json.dumps(names)
    db.session.commit()
    return True


def set_team_names(tsdb_id: int, names) -> list:
    """Save the names a person added for a team and match again: the one writer of
    SportsTeam.own_names. They are read like TheSportsDB's names and survive every lookup.
    Returns what was saved, or None when the team is gone. Raises ValueError for too many."""
    from .scheduler import queue_sports_match
    cleaned = clean_team_names(names)
    if not _write_team_names(tsdb_id, cleaned):
        return None
    queue_sports_match(reason='a team\'s names changed')
    return cleaned


def team_names_context(league_id: int) -> list:
    """[{id, name, theirs, own}] for each team the league's stored schedule names, by name: what
    TheSportsDB calls it and what a person added. Two queries."""
    from .sports_data import _league_team_ids
    ids = _league_team_ids(league_id)
    if not ids:
        return []
    out = []
    for t in SportsTeam.query.filter(SportsTeam.tsdb_id.in_(ids)).all():
        theirs = list(dict.fromkeys([t.full_name] + json.loads(t.names or '[]')))
        out.append({'id': t.tsdb_id, 'name': t.full_name, 'theirs': theirs, 'own': json.loads(t.own_names or '[]')})
    return sorted(out, key=lambda t: t['name'].casefold())


def suggested_terms(league) -> list:
    """Known names for this league it does not have yet (design 5.1)."""
    from .sports_data import KNOWN_EXTRA_TERMS
    have = {t.lower() for t in json.loads(league.match_terms or '[]')}
    return [t for t in KNOWN_EXTRA_TERMS.get(league.tsdb_id, ()) if t.lower() not in have]


def category_accounts() -> dict:
    """{category name: {account id: channels}} across every account, in one grouped query."""
    out = defaultdict(dict)
    for name, account_id, n in (db.session.query(Channel.category_name, Channel.account_id, db.func.count(Channel.id))
                                .filter(Channel.category_name.isnot(None), Channel.category_name != '')
                                .group_by(Channel.category_name, Channel.account_id).all()):
        out[name][account_id] = n
    return out


def category_counts() -> dict:
    """{category name: channels} across every account."""
    return {name: sum(by_account.values()) for name, by_account in category_accounts().items()}


def category_catalog(league) -> list:
    """Every category on the user's accounts, for the search in a league's Add categories dialog, as [{name, channels, tied, other, accounts}], most
    channels first. `other` is the name of another league the category is tied to, since the matcher
    reads a category tied to another league as that league's (LeagueText.other_categories);
    `accounts` is [[account id, channels]], most channels first."""
    tied = {c.category_name for c in SportsLeagueCategory.query.filter_by(league_id=league.id).all()}
    elsewhere = {}
    for name, league_name in (db.session.query(SportsLeagueCategory.category_name, SportsLeague.name)
                              .join(SportsLeague, SportsLeague.id == SportsLeagueCategory.league_id)
                              .filter(SportsLeagueCategory.league_id != league.id)
                              .order_by(SportsLeague.name).all()):
        elsewhere.setdefault(name, league_name)
    out = [{'name': name, 'channels': sum(by_account.values()), 'tied': name in tied, 'other': elsewhere.get(name),
            'accounts': sorted(([a, n] for a, n in by_account.items()), key=lambda an: (-an[1], an[0]))}
           for name, by_account in category_accounts().items()]
    return sorted(out, key=lambda c: (-c['channels'], c['name']))


def category_offer(league) -> list:
    """Categories on the user's accounts whose name holds one of the league's names, or one of the
    names guides are known to use for it that it does not have yet (`via` says which, design 5.1),
    as the rows of category_catalog. Only a person turns one on (design 5.2)."""
    terms = [normalize(t) for t in json.loads(league.match_terms or '[]') if normalize(t)]
    known = [(t, normalize(t)) for t in suggested_terms(league) if normalize(t)]
    out = []
    for row in category_catalog(league):
        name = normalize(row['name'])
        if any(_has(name, t) for t in terms):
            out.append({**row, 'via': None})
            continue
        via = next((t for t, n in known if _has(name, n)), None)
        if via is not None:
            out.append({**row, 'via': via})
    return out


@retry_on_locked()
def _write_categories(league_id: int, add: list, remove: list, replay: dict):
    """[(name, replays only)] for each category newly tied, or None when the league is gone."""
    if db.session.get(SportsLeague, league_id) is None:
        db.session.rollback()
        return None
    have = {c.category_name: c for c in SportsLeagueCategory.query.filter_by(league_id=league_id).all()}
    added = []
    for name in add:
        if name not in have:
            have[name] = SportsLeagueCategory(league_id=league_id, category_name=name,
                                              is_replay=bool(re.search(r'\breplays?\b', name, re.I)))
            db.session.add(have[name])
            added.append(name)
    for name in remove:
        if name in have:
            db.session.delete(have.pop(name))
    for name, value in replay.items():
        if name in have:
            have[name].is_replay = bool(value)
    added = [(name, bool(have[name].is_replay)) for name in added if name in have]
    db.session.commit()
    return added


def change_categories(league_id: int, add=(), remove=(), replay=None):
    """Tie categories to a league, untie them, or flip Replays only, then match again. A name is
    kept as typed, since the search treats a category by name across accounts. A new one whose name
    says replay starts with Replays only on; the person can turn it off. Returns [(name, replays
    only)] for each category newly tied, so the page can say what it switched on by itself, or None
    when the league is gone."""
    from .scheduler import queue_sports_match
    # As given, spaces and all: it has to equal Channel.category_name, which a sync stores raw.
    add = [n[:255] for n in add if n.strip()]
    added = _write_categories(league_id, add, list(remove), dict(replay or {}))
    if added is None:
        return None
    queue_sports_match(reason='a league\'s categories changed')
    return added


def replay_category_live_games(league_id: int, now: datetime) -> dict:
    """{category: games} for the league's Replays-only categories that hold a strong listing of a
    game still to come at that game's own start. Such a listing reads as the live airing, and the
    category makes it a replay (_airing), which an auto-record rule and a sports channel then skip:
    prod's NHL Center Ice lost its live games this way for a day (dev/changelog/1582). One query."""
    rows = (on_lead(db.session.query(Channel.category_name, SportsMatch.event_id, SportsMatch.program_start_time,
                                     SportsEvent.start_at, SportsEvent.guide_start).select_from(SportsMatch))
            .join(SportsEvent, SportsEvent.id == SportsMatch.event_id)
            .join(SportsLeagueCategory, and_(SportsLeagueCategory.league_id == SportsEvent.league_id,
                                             SportsLeagueCategory.category_name == Channel.category_name))
            .filter(SportsEvent.league_id == league_id, SportsLeagueCategory.is_replay.is_(True),
                    SportsMatch.kind == SPORTS_MATCH_KIND_GUIDE, SportsMatch.strength == SPORTS_MATCH_STRONG,
                    SportsMatch.rejected_at.is_(None), SportsMatch.gone_since.is_(None),
                    SportsMatch.program_start_time >= now - AGREE).all())
    games = defaultdict(set)
    for category, event_id, listed, start, guide_start in rows:
        if any(s is not None and abs(listed - s) <= AGREE for s in (start, guide_start)):
            games[category].add(event_id)
    return {category: len(ids) for category, ids in games.items()}


# ---------------------------------------------------------------------------
# A match is of a provider channel (dev/changelog/2044)
# ---------------------------------------------------------------------------

def forget_provider_channels(provider_channel_ids) -> int:
    """Delete every match of these provider channels: the ones a channel delete leaves with no
    row (provider_channels.losing_last_carrier(), asked before the rows go) and the ones the
    fold removed. A stream another account still carries keeps its matches, so deleting one
    account's row never takes a game off the others. Does not commit. Returns how many went."""
    gone = 0
    for chunk in chunked(sorted({int(p) for p in provider_channel_ids if p is not None}), 900):
        gone += SportsMatch.query.filter(SportsMatch.provider_channel_id.in_(chunk)).delete(
            synchronize_session=False)
    return gone


def _fold_into(keep, other) -> None:
    """`other` is the same match as `keep`, made on another copy of the stream: `keep` takes the
    earlier first sighting and the later last one, stays listed when either is, and stays
    rejected when either was, by the answer that rejected it. Then `other` goes."""
    firsts = [t for t in (keep.first_seen, other.first_seen) if t is not None]
    lasts = [t for t in (keep.last_seen, other.last_seen) if t is not None]
    keep.first_seen = min(firsts) if firsts else None
    keep.last_seen = max(lasts) if lasts else None
    if keep.gone_since is not None and other.gone_since is not None:
        keep.gone_since = max(keep.gone_since, other.gone_since)
    else:
        keep.gone_since = None
    if other.rejected_at is not None and (keep.rejected_at is None or other.rejected_at < keep.rejected_at):
        keep.rejected_at, keep.avoid_id = other.rejected_at, other.avoid_id


def _match_key(m) -> tuple:
    if m.kind == SPORTS_MATCH_KIND_GUIDE:
        return m.kind, m.event_id, m.program_start_time, m.title_key
    if m.kind in (SPORTS_MATCH_KIND_CHANNEL_NAME, SPORTS_MATCH_KIND_TEAM_CHANNEL):
        return m.kind, m.event_id
    raise ValueError(f'Unknown sports match kind "{m.kind}"')


def provider_channels_changed(merges: dict, removed) -> None:
    """The fold's recompute merged provider channels (`merges`, {merged id: the id it became})
    or removed some (`removed`): the matches follow. A merged channel's matches move to the
    channel it became, one that is the same match there folding into it (_fold_into()), and the
    listing a recording was made from moves with them; a removed channel's go. Called by
    duplicate_streams.recompute(), inside its transaction; no commit. Three queries per 400
    merged channels, whatever they hold, and one per 900 removed."""
    from .database import Recording
    from .migrations import _BF_SPORTS_MATCH_CHANNELS, obligation_pending
    merges = {int(old): int(new) for old, new in (merges or {}).items() if new is not None and old != new}
    removed = {int(p) for p in (removed or ())} - set(merges)
    if not merges and not removed:
        return
    if obligation_pending(_BF_SPORTS_MATCH_CHANNELS):
        # Until backfill_provider_channels() has run the table is empty; it reads the rows'
        # provider channels as they then are.
        return
    moved = folded = 0
    for chunk in chunked(sorted(merges), 400):
        moving = SportsMatch.query.filter(SportsMatch.provider_channel_id.in_(chunk)).order_by(SportsMatch.id).all()
        there = {(o.provider_channel_id,) + _match_key(o): o for o in SportsMatch.query.filter(
            SportsMatch.provider_channel_id.in_(sorted({merges[m.provider_channel_id] for m in moving}))).all()
        } if moving else {}
        for m in moving:
            to = merges[m.provider_channel_id]
            same = there.get((to,) + _match_key(m))
            if same is None:
                m.provider_channel_id = to  # provider-channel-write-ok: a match's pointer follows a merge
                there[(to,) + _match_key(m)] = m
                moved += 1
            else:
                _fold_into(same, m)
                db.session.delete(m)
                folded += 1
        db.session.flush()
        # Few recordings hold a source listing, so one read per chunk and a write per hit.
        for rec in Recording.query.filter(Recording.source_provider_channel_id.in_(chunk)).all():
            rec.source_provider_channel_id = merges[rec.source_provider_channel_id]
    dropped = forget_provider_channels(removed)
    if moved or folded or dropped:
        log.info('Sports: %d match(es) moved with a provider channel that was merged into another, %d were '
                 'already there and folded in, and %d went with a channel that was removed', moved, folded, dropped)


def backfill_provider_channels() -> None:
    """Migration 183's obligation (dev/changelog/2044): fill sports_matches, which that step left
    empty, from the table it kept aside, each match on the provider channel of the row it named.
    The matches of one stream's copies become one, by _fold_into()'s rule: the copy still listed
    first, then a strong one, then the row the stream shows as, then the oldest, with a rejection
    on any copy kept. A match whose row is gone, or has no provider channel, names nothing and is
    left out. A recording's source listing gets its row's provider channel the same way. Run from
    create_app() after provider_channels.backfill().

    Rebuilds the table from the kept one in the commit that drops it and stamps the ledger, so a
    retry starts from the same rows."""
    from sqlalchemy import text
    from .migrations import (SPORTS_MATCHES_BEFORE_183, _BF_SPORTS_MATCH_CHANNELS, finish_obligation,
                             obligation_pending)
    if not obligation_pending(_BF_SPORTS_MATCH_CHANNELS):
        return
    cols = ('id', 'event_id', 'kind', 'program_start_time', 'program_stop_time', 'title_key', 'episode_key',
            'program_title', 'program_sub_title', 'strength', 'airing', 'reason', 'first_seen', 'last_seen',
            'gone_since', 'rejected_at', 'avoid_id')

    @retry_on_locked()
    def _move_and_commit():
        kept = db.session.execute(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:n"),
                                  {'n': SPORTS_MATCHES_BEFORE_183}).fetchone()
        before = folded = lost = disagreed = 0
        if kept:
            db.session.execute(text('DELETE FROM sports_matches'))
            # A column a kept table lacks reads as NULL: a saved copy of an older table can be
            # handed to this backfill by a dev tool.
            has = {r[1] for r in db.session.execute(text(f'PRAGMA table_info({SPORTS_MATCHES_BEFORE_183})'))}
            rows = db.session.execute(text(
                f'SELECT {", ".join(("o." + c) if c in has else f"NULL AS {c}" for c in cols)}, '
                'c.provider_channel_id AS pc, '
                'CASE WHEN p.lead_channel_id = o.channel_id THEN 0 ELSE 1 END AS not_lead '
                f'FROM {SPORTS_MATCHES_BEFORE_183} o '
                'LEFT JOIN channels c ON c.id = o.channel_id '
                'LEFT JOIN provider_channels p ON p.id = c.provider_channel_id ORDER BY o.id')).mappings().all()
            before = len(rows)
            groups = {}
            for r in rows:
                if r['pc'] is None:
                    lost += 1
                    continue
                if r['kind'] == SPORTS_MATCH_KIND_GUIDE:
                    key = (r['kind'], r['event_id'], r['pc'], r['program_start_time'], r['title_key'])
                elif r['kind'] == SPORTS_MATCH_KIND_CHANNEL_NAME:
                    key = (r['kind'], r['event_id'], r['pc'])
                else:
                    raise ValueError(f'Unknown sports match kind "{r["kind"]}"')
                groups.setdefault(key, []).append(r)
            out = []
            for parts in groups.values():
                parts.sort(key=lambda r: (r['gone_since'] is not None, r['strength'] != SPORTS_MATCH_STRONG,
                                          r['not_lead'], r['id']))
                keep = {c: parts[0][c] for c in cols}
                keep['provider_channel_id'] = parts[0]['pc']
                for other in parts[1:]:
                    folded += 1
                    for name, pick in (('first_seen', min), ('last_seen', max)):
                        both = [t for t in (keep[name], other[name]) if t is not None]
                        keep[name] = pick(both) if both else None
                    if other['rejected_at'] is not None and (keep['rejected_at'] is None
                                                             or other['rejected_at'] < keep['rejected_at']):
                        keep['rejected_at'], keep['avoid_id'] = other['rejected_at'], other['avoid_id']
                if len({r['rejected_at'] is None for r in parts}) > 1:
                    disagreed += 1
                out.append(keep)
            names = ', '.join(cols + ('provider_channel_id',))
            binds = ', '.join(f':{c}' for c in cols + ('provider_channel_id',))
            for chunk in chunked(out, 500):
                db.session.execute(text(f'INSERT INTO sports_matches ({names}) VALUES ({binds})'), chunk)
            db.session.execute(text(f'DROP TABLE {SPORTS_MATCHES_BEFORE_183}'))
        sources = db.session.execute(text(
            'UPDATE recordings SET source_provider_channel_id = '
            '(SELECT c.provider_channel_id FROM channels c WHERE c.id = recordings.source_channel_id) '
            'WHERE source_channel_id IS NOT NULL AND source_provider_channel_id IS NULL')).rowcount
        finish_obligation(_BF_SPORTS_MATCH_CHANNELS)
        db.session.commit()
        return before, folded, lost, disagreed, sources

    before, folded, lost, disagreed, sources = _move_and_commit()
    log.info('Sports: %d match(es) moved onto their provider channel: %d were a copy of a match another '
             'account\'s row of the same stream already had and folded into it, %d named a row that is gone '
             'and were left out, and %d recording(s) had the listing they were made from moved the same way',
             before, folded, lost, sources)
    if disagreed:
        log.warning('Sports: %d match(es) had been marked a wrong match on one account\'s copy of a stream '
                    'and not on another; each stays marked, since the answer was about the channel', disagreed)
