"""Process-wide admission control for database-heavy background work.

**The defect this closes.** Every mutual-avoidance rule between background jobs used to be
shaped `if other_actor.is_running(): defer` - a check, then a start, with nothing holding
the two together. Two jobs that check within the same millisecond both see "clear" and both
proceed. Observed for real while restoring a 1.5 GB database into a fresh container: the
boot log reads `02:23:45,298 Fetching M3U for account 1` then `02:23:45,302 Starting channel
test run: 17 channels`, because the sync's tester check ran in the 4 ms window before the
tester registered itself, so the documented deferral never fired. Startup is the worst case,
since APScheduler fires every missed catch-up job at once on separate worker threads.

**The mechanism.** One lock spans "read who is running" and "register me", so the decision
and the start cannot be pulled apart. A caller asks `try_start(kind, label)` and gets either
a `Ticket` (it is registered and may proceed) or a `Refusal` naming what blocked it. There
is no other correct way to ask - a caller that reads `active_kinds()` and then starts has
rebuilt the original race.

**This is the database/CPU axis, not the provider-connection axis.** `DESIGN-concurrency.md`
models contention over provider connections, deliberately keeps sync out of its slot system,
and is settled - nothing here re-decides it. What had no model at all was contention over
the database: several large writers arriving at one SQLite file at once. Reasoning and the
yield-order argument: `dev/docs/DESIGN-db-admission.md`.

**Recordings are deliberately not clients of this registry.** A recording never waits and is
never refused, so a ticket buys the recorder nothing; what every other actor needs is "is a
recording running or imminent", and the authority for that is the database
(`REC_STATUS_IN_PROGRESS` plus the SCHEDULED lookahead), which is correct across a restart
and across processes as an in-memory flag would not be. Those guards stay where they are and
run *before* the admission call. A leaked recording ticket would also silently block all
background work for the length of a recording.

**Two rules for anyone extending this module:**

1. **The admission lock is a leaf.** Never hold it across a database query, a `load_config()`,
   a log call, or any call into another module. Everything under `_lock` is dict and tuple
   work on in-memory state. This is what keeps the registry out of any lock-ordering cycle
   (`DESIGN-concurrency.md` §2 verified none exists; this module must not introduce one).
   Callers may take the lock while holding their own module lock - the tester does - but
   never the reverse.
2. **Every ticket is released in a `finally`, on every terminal path.** A ticket that leaks
   blocks its kind's dependents for the life of the process. `release()` is idempotent so a
   defensive second call is free, and `describe_active()` exists so a leak is diagnosable
   rather than mysterious.
"""
import logging
import threading
from dataclasses import dataclass
from datetime import datetime

log = logging.getLogger(__name__)

KIND_TESTER = 'tester'
KIND_SYNC = 'sync'
KIND_REBUILD = 'rebuild'
KIND_MAINTENANCE = 'maintenance'
KIND_HIDING = 'hiding'
KIND_LEDGER = 'ledger'
KIND_RULES = 'rules'
KIND_EPG_SCAN = 'epg_scan'
KIND_SPORTS_MATCH = 'sports_match'
KIND_EPG_CHECK = 'epg_check'
KIND_OUTPUT_CATEGORIES = 'output_categories'
KIND_CHANNEL_DELETE = 'channel_delete'
KIND_EPG_CHANGE = 'epg_change'
KIND_EVENT_CATEGORIES = 'event_categories'

# Human prose for a refusal message, so a refused caller can hand the reason straight to a
# user-facing surface without restating it. Keep these lowercase noun phrases - they are
# composed into "<label> is already running".
KIND_LABELS = {
    KIND_TESTER: 'a channel test run',
    KIND_SYNC: 'an account sync',
    KIND_REBUILD: 'a search index rebuild',
    KIND_MAINTENANCE: 'database maintenance',
    KIND_HIDING: 'a channel hide rule pass',
    KIND_LEDGER: 'an account stats catch-up',
    KIND_RULES: 'an auto-record rule check',
    KIND_EPG_SCAN: 'an EPG similarity scan',
    KIND_SPORTS_MATCH: 'matching sports schedules to the guide',
    KIND_EPG_CHECK: 'comparing EPG sources',
    KIND_OUTPUT_CATEGORIES: 'refreshing channel collections and the IPTV output\'s categories',
    KIND_CHANNEL_DELETE: 'a channel delete',
    KIND_EPG_CHANGE: 'an EPG source change',
    KIND_EVENT_CATEGORIES: 'finding event categories',
}

# The yield order, as a table rather than as branches scattered across four modules.
# `BLOCKED_BY[kind]` names every kind whose presence refuses `kind`. Reading down:
#
# - The **tester** yields to nothing on this axis. It is the lightest database user of the
#   four (a handful of rows per channel) and the longest-running, so making anything defer
#   it would starve that thing for hours. Its own single-run-globally check
#   (`channel_tester._state.is_running` under `channel_tester._lock`) remains the authority
#   for tester-vs-tester, and is already race-free; an empty tuple here means the tester is
#   *registering* its presence for everyone else to see, not asking permission.
# - **Sync** yields to the tester (the polarity settled in `DESIGN-concurrency.md` §5.2, kept
#   verbatim) and to another sync. Cross-account syncs were only ever kept apart by a
#   5-minute start stagger, which a big playlist outlasts.
# - **Rebuild** yields to sync: a rebuild reads the tables a sync is still writing, and the
#   sync's own close-out rebuild will cover that work anyway. The sync close-out's own
#   rebuild passes force=True - it is the tail of an already-admitted sync, not a competitor.
#   It also yields to another rebuild, which matters only to the one caller that asks rather
#   than forces (the index janitor): _rebuild_lock in app/search_index.py would otherwise
#   make it *wait out* a manual rebuild - up to ~76s parked on a scheduler thread - to then
#   rebuild an index that was just rebuilt. The forcing callers are unaffected, so this entry
#   costs them nothing.
# - **Hiding** - the channel-hide-rule materializer (app/channel_hiding.py) - yields to sync
#   and to itself, the same shape as rebuild and for the first of the same reasons: it
#   rewrites `channels` rows a sync is still writing. It deliberately does NOT yield to the
#   tester (hours long, and hiding would starve behind it) or to a rebuild (up to ~76s, and
#   the caller here is a person who just saved a rule and is waiting on the answer). A
#   refusal is never silent: the rule is saved either way and a retry is queued, so the only
#   cost of yielding is that the new answer lands late.
# - **Ledger** - the account stats catch-up (app/account_stats.py), only ever the large
#   first-run or timezone-change fold; routine folds are small and run inline without a
#   ticket. It yields to sync, to maintenance and to itself, and refuses nothing: its only
#   cost to anyone else is a late number on the Accounts pages, which say so while it runs.
# - **Rules** - an auto-record rule evaluation (app/auto_rules.py) - yields to sync (it reads
#   the listings a sync is rewriting), to a rebuild (the index is half-filled while it runs),
#   to maintenance and to itself (two evaluations at once could both create one recording).
#   The refusable rebuild and maintenance yield to it in turn: both are deferrable and an
#   evaluation takes seconds. Sync deliberately does not - a refused sync writes a skipped
#   row into the account's own history for a few seconds' wait, and the sync's import
#   queues the next evaluation anyway (DESIGN-autoschedule.md §4.2).
# - **EPG scan** - the EPG similarity scan (app/epg_similarity.py), a person's manual run
#   over every listing the database holds, about half a minute on a full guide. It yields
#   to sync and to maintenance, the two things that rewrite the listings it reads, and to
#   itself. Maintenance yields to it in turn: a scan is short, and EPG cleanup deleting
#   rows under it would make its numbers describe nothing.
# - **Sports match** - matching TheSportsDB's events to guide rows (app/sports_match.py). It
#   yields to sync and to a rebuild, which rewrite the listings it reads, to maintenance,
#   whose EPG cleanup deletes them, and to itself. Nothing yields to it but maintenance: it is
#   a few seconds per league and queues itself again when refused (DESIGN-sports-data.md 6.6).
# - **EPG check** - comparing the EPG sources an account reads, channel by channel, for the
#   scorecard (app/epg_scorecard.py, dev/changelog/1717). About half a minute on prod, queued
#   after a guide import. It yields to sync and to maintenance, which rewrite and delete the
#   listings it reads, and to itself; maintenance yields to it in turn, as to the EPG scan.
#   A refusal queues the next try.
# - **Up next** - making the Up next channels' pictures ahead (app/sports_up_next.py). It is CPU
#   work, an encode of about 14 s for four pages at a low priority, and a few reads, so it yields
#   only to itself: the next run is five minutes away, and two at once would make one clip twice.
#   Nothing yields to it.
# - **Output categories** - refreshing channel collections and the IPTV output's dynamic categories
#   (app/dynamic_categories.py, DESIGN-output-feed.md 17.6): one channel search per category and
#   a few writes. It yields to what an auto-record rule check yields to, for the same reasons -
#   sync (it reads the channel list a sync is rewriting), a rebuild (the index is half-filled),
#   maintenance - and to itself. Nothing yields to it: a refusal records why on the category
#   and queues the next try.
# - **Channel delete** - a person's bulk delete of channels (Delete missing channels,
#   routes/channels.py; an account's delete does not take it, since it stops its own sync
#   first and this kind yields to sync). It commits a chunk of channels at a time so
#   every other writer gets in between (dev/changelog/1943), which is also what lets
#   work that reads channels see half a delete. So the readers and writers of the channel list
#   yield to it: sync, a rebuild, hide rules, rule checks, the EPG scan and check, sports
#   matching, the output's categories and maintenance. It yields to sync (which upserts the
#   channels it would delete), to maintenance, to an EPG source change (which re-resolves
#   channels) and to itself. A refusal is answered to the person who asked, who tries again.
# - **EPG source change** - deleting, reordering or stopping a source by hand
#   (app/epg_sources.py), which moves listings between the two tables in committed batches for
#   tens of seconds on a large account. What reads or rewrites those listings yields to it:
#   sync and a source refresh, rule checks, the EPG scan and check, sports matching and
#   maintenance. It yields to a channel delete, maintenance and itself. It does NOT yield to
#   sync: the routes already refuse while a source they touch is being refreshed, and a sync of
#   an unrelated account is no reason to refuse a person.
# - **Event categories** - counting which categories' guides carry event markers, and marking the
#   checks of a category that started or stopped being an event one (app/event_categories.py). About
#   a second, more when a big category changed. It reads every listing and rewrites scores, so it
#   yields to what the EPG check yields to, and to itself; maintenance yields to it in turn. A
#   refusal queues the next try.
# - **Maintenance** yields to everything but the ledger, itself included. It is the most
#   deferrable work in the app (pruning, retention, WAL reporting) and the heaviest per run,
#   because EPG cleanup drags a `programs` index update and compaction behind it.
#
# Recordings appear in no tuple by design - see the module docstring.
_DELETE, _EPG = KIND_CHANNEL_DELETE, KIND_EPG_CHANGE
BLOCKED_BY = {
    KIND_TESTER: (),
    KIND_SYNC: (KIND_TESTER, KIND_SYNC, _DELETE, _EPG),
    KIND_REBUILD: (KIND_SYNC, KIND_REBUILD, KIND_RULES, _DELETE),
    KIND_HIDING: (KIND_SYNC, KIND_HIDING, _DELETE),
    KIND_LEDGER: (KIND_SYNC, KIND_MAINTENANCE, KIND_LEDGER),
    KIND_RULES: (KIND_SYNC, KIND_REBUILD, KIND_MAINTENANCE, KIND_RULES, _DELETE, _EPG),
    KIND_EPG_SCAN: (KIND_SYNC, KIND_MAINTENANCE, KIND_EPG_SCAN, _DELETE, _EPG),
    KIND_SPORTS_MATCH: (KIND_SYNC, KIND_REBUILD, KIND_MAINTENANCE, KIND_SPORTS_MATCH, _DELETE, _EPG),
    KIND_EPG_CHECK: (KIND_SYNC, KIND_MAINTENANCE, KIND_EPG_CHECK, _DELETE, _EPG),
    KIND_OUTPUT_CATEGORIES: (KIND_SYNC, KIND_REBUILD, KIND_MAINTENANCE, KIND_OUTPUT_CATEGORIES,
                             _DELETE),
    KIND_CHANNEL_DELETE: (KIND_SYNC, KIND_MAINTENANCE, _DELETE, _EPG),
    KIND_EPG_CHANGE: (KIND_MAINTENANCE, _DELETE, _EPG),
    KIND_EVENT_CATEGORIES: (KIND_SYNC, KIND_MAINTENANCE, KIND_EVENT_CATEGORIES, _DELETE, _EPG),
    KIND_MAINTENANCE: (KIND_TESTER, KIND_SYNC, KIND_REBUILD, KIND_HIDING, KIND_RULES,
                       KIND_EPG_SCAN, KIND_SPORTS_MATCH, KIND_EPG_CHECK, KIND_MAINTENANCE,
                       KIND_EVENT_CATEGORIES, _DELETE, _EPG),
}


@dataclass(frozen=True)
class Ticket:
    """Permission to run, and the handle that must be released when the work ends."""
    kind: str
    label: str
    seq: int
    started_at: datetime
    granted: bool = True
    #: What this run is, when its kind's own label would name it wrong to whoever it
    #: blocks: a lineup refresh holds the sync ticket and is no account sync. A lowercase
    #: noun phrase, composed into "<what> is already running" like KIND_LABELS.
    what: str = ''


@dataclass(frozen=True)
class Refusal:
    """Permission denied, with the blocker named. `reason` is user-facing prose."""
    kind: str
    blocked_by: str
    reason: str
    granted: bool = False


_lock = threading.Lock()
_active = {}     # seq -> Ticket
_next_seq = 1


def _age_phrase(started_at, now):
    seconds = int((now - started_at).total_seconds())
    if seconds < 60:
        return f'{seconds}s'
    return f'{seconds // 60}m'


def try_start(kind: str, label: str = '', force: bool = False, ignoring: tuple = (),
              what: str = ''):
    """Ask permission to start `kind`, and register it in the same breath.

    Returns a `Ticket` (`.granted` True) or a `Refusal` (`.granted` False). Check
    `.granted` - never `active_kinds()` followed by a start, which is the race this module
    exists to close.

    `what` says what the run is where the kind's label would misname it to a caller it
    refuses (Ticket.what).

    `label` names this particular run for the log line and for a refusal message someone
    else reads ('Account 3', 'daily maintenance'). `force=True` registers unconditionally
    and never refuses: it is for actions a present user has already been warned about and
    chosen to take (the manual sync and manual rebuild override paths,
    `DESIGN-concurrency.md` §5.4), and for work that is the tail of an already-admitted run.
    `ignoring` waves through only the named kinds, for a caller the user has told to run
    alongside one blocker but which must still yield to the others (app/sync_queue.py).

    Callers must apply their recording guards *before* calling this - recordings are not
    clients of this registry (see the module docstring).
    """
    if kind not in BLOCKED_BY:
        raise ValueError(f'unknown admission kind {kind!r}')

    global _next_seq
    now = datetime.utcnow()
    blockers = BLOCKED_BY[kind]

    with _lock:
        blocker = None
        if not force:
            for held in _active.values():
                if held.kind in blockers and held.kind not in ignoring:
                    blocker = held
                    break
        if blocker is None:
            seq = _next_seq
            _next_seq += 1
            ticket = Ticket(kind=kind, label=label, seq=seq, started_at=now, what=what)
            _active[seq] = ticket
        else:
            ticket = None
            blocker_kind = blocker.kind
            blocker_what = blocker.what
            blocker_label = blocker.label
            blocker_age = _age_phrase(blocker.started_at, now)

    # Logging is I/O, so it happens outside the lock - see rule 1 in the module docstring.
    if ticket is not None:
        log.info('Admission: %s started%s%s', kind,
                 f' ({label})' if label else '',
                 ' [forced]' if force else '')
        return ticket

    detail = f'{blocker_what or KIND_LABELS[blocker_kind]} is already running'
    if blocker_label:
        detail += f' ({blocker_label})'
    detail += f', started {blocker_age} ago'
    log.info('Admission: %s refused%s - %s', kind, f' ({label})' if label else '', detail)
    return Refusal(kind=kind, blocked_by=blocker_kind, reason=detail)


def release(ticket) -> None:
    """Give back a ticket. Idempotent, and a no-op for a Refusal, so a `finally` can call it
    unconditionally without the caller re-deriving whether permission was ever granted."""
    if ticket is None or not getattr(ticket, 'granted', False):
        return
    with _lock:
        removed = _active.pop(ticket.seq, None)
    if removed is not None:
        log.info('Admission: %s finished%s', ticket.kind,
                 f' ({ticket.label})' if ticket.label else '')


def active_kinds() -> set:
    """The kinds currently holding a ticket. Diagnostics and UI only - deciding whether to
    start from this is the check-then-act race this module replaces."""
    with _lock:
        return {t.kind for t in _active.values()}


def describe_active() -> list:
    """`[(kind, label, age_seconds)]` for every held ticket, newest last. For the logs and
    for finding a leaked ticket, which otherwise presents only as work that never runs."""
    now = datetime.utcnow()
    with _lock:
        held = sorted(_active.values(), key=lambda t: t.seq)
    return [(t.kind, t.label, int((now - t.started_at).total_seconds())) for t in held]


def reset_for_tests() -> None:
    """Drop every ticket. Test-support only: a run abandoned mid-flight would otherwise
    refuse the next test module's work (tests/support/app.py::reset_module_globals)."""
    global _next_seq
    with _lock:
        _active.clear()
        _next_seq = 1
