"""Hiding channels: the effective answer, its one writer, and the display sentence.

A hidden channel is not offered to you - not in either grain of the channel search, not in
any picker built on that engine, not in the counts. It keeps its detail page, reachable
directly by id, which is where you un-hide it.

**Hiding decides where a channel is OFFERED and nothing else.** It never stops a recording,
never removes a guide row, never touches group membership, and never affects which member a
group records from. That is what keeps `Channel.in_guide` meaning exactly one thing.

Four sources stack into one answer, and a channel is hidden if any of them says so:

1. its category matches a GLOB pattern rule,
2. its category was picked by exact name,
3. its name matches a GLOB pattern rule,
4. the user hid that exact channel by hand.

Sources 1-3 are `ChannelHideRule` rows, global or scoped to one account; source 4 is a
column on `channels`. Source 4 overrides the other three in BOTH directions: it can
force-hide a channel no rule matches and force-show one that several do.

**Resolution order is 1, 2, 3, 4, and it is a performance decision rather than a semantic
one** - the four sources OR together, so the only thing order changes is which name lands in
`hidden_reason`. It is worth honoring anyway: categories resolve against the CATEGORY LIST
(1,719 distinct values here) and not against the channel table, so a category GLOB is 1,719
string tests where a name GLOB is 136,940 per pattern. `resolve_rules()` does that first
half; the single UPDATE in `recompute()` does the second.

A fifth kind of rule (`HIDE_TARGET_LINEUP_REPEAT`) hides lines of a lineup and never a channel
row, so nothing here but the save, the preview and the materialize's call into
`provider_lineups.apply_hide_rules()` reads it (app/lineup_headings.py, dev/changelog/2471).

Patterns are SQLite `GLOB` - `*`, `?` and `[...]`, natively case-sensitive, matched against
the WHOLE string. So `A?` is an `A` and exactly one more character, `A*` is anything starting
with `A`, `*A*` is an `A` anywhere, `*A` ends in one, and `A*Z` starts with `A` and ends with
`Z`. Verified against SQLite itself rather than assumed, and pinned by
`tests/test_channel_hide_rules.py::GlobSemanticsTests`.

**Guide/group membership DEFERS a hide, it never refuses one.** A channel in the TV Guide or
in any channel group stays visible even when a source says hide, and its page says so. Remove
it from the guide or the group and it drops out on its own at the next recompute. Uniform
across all four sources, including a hand-hide: a refusal would make the user remove the
channel from the guide, come back, and hide it again, while a deferral records the intent and
honors it the moment the blocker clears. It is also what lets a bulk hide of 100 channels
where 1 is protected hide 99 and report the 1, rather than failing the batch. Same move the
group format lock makes - a constraint filters where the thing is chosen and never mutates
stored intent.

**Two kinds of column, and they must not blur.** `Channel.hidden_override` is the human's
answer to a judgment call, written only by `set_hidden_override()` and by nothing else, ever.
`Channel.hidden` / `.hidden_reason` / `.hidden_deferred` are the opposite: a derived cache
written only by `recompute()`, never by a human and never by a route. `Account.hidden_
channel_count` is the same second kind, one level up - nothing but a count of `hidden`, kept
current by `refresh_hidden_channel_counts()` from inside `recompute()` itself, and by nothing
else except the missing-channel sweep's own hard delete of hidden rows.

Design, reasoning and measurements: dev/docs/DESIGN-channel-hiding.md, dev/changelog/775
(the schema and source 4), dev/changelog/776 (the rule engine) and dev/changelog/783 (the
counts).
"""
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import and_, case, delete, func, null, or_, not_, select, update
from sqlalchemy.orm import aliased

from . import admission, db, duplicate_streams
from .database import (Account, Channel, ChannelEvent, ChannelGroupMember, ChannelHideRule,
                       EPGEntry, EpgAlternateEntry, EpgChannelStretch, CHANNEL_HIDE_OVERRIDE_CHANGED, HIDE_TARGETS,
                       ProviderChannel, HIDE_TARGET_LINEUP_REPEAT,
                       HIDE_TARGET_CATEGORY_EXACT, HIDE_TARGET_CATEGORY_GLOB,
                       HIDE_TARGET_NAME_GLOB)
from .db_utils import in_ids, retry_on_locked

log = logging.getLogger(__name__)

#: `Channel.hidden_reason` values - which source produced the current answer. The three rule
#: sources deliberately share their `ChannelHideRule.target` spelling: one fact ("a category
#: GLOB did this") with one name, rather than a reason vocabulary that has to be mapped onto
#: a target vocabulary every time a surface wants to explain itself.
HIDE_REASON_MANUAL         = 'manual'
HIDE_REASON_CATEGORY_GLOB  = HIDE_TARGET_CATEGORY_GLOB
HIDE_REASON_CATEGORY_EXACT = HIDE_TARGET_CATEGORY_EXACT
HIDE_REASON_NAME_GLOB      = HIDE_TARGET_NAME_GLOB
#: A lineup's line only (`ProviderLineupEntry.hidden_reason`), never a channel's.
HIDE_REASON_LINEUP_REPEAT  = HIDE_TARGET_LINEUP_REPEAT

HIDE_REASON_LABELS = {
    HIDE_REASON_MANUAL: 'you hid it',
    HIDE_REASON_CATEGORY_GLOB: 'its category matches a rule',
    HIDE_REASON_CATEGORY_EXACT: 'its whole category is hidden',
    HIDE_REASON_NAME_GLOB: 'its name matches a rule',
}

#: The longest pattern `validate_pattern()` accepts, matching the column width.
MAX_PATTERN_LENGTH = 512

#: The global name rules a new install starts with: the divider rows a provider puts between
#: its sections ("##### NEWS #####"), which are not channels and cannot be recorded. Ordinary
#: rules once written - edited or deleted like any other, and never written again, because
#: the only writers are the fresh-install seed and migration 98, each of which runs once.
#: `##*##` and `♬♬*♬♬` are measured: 3,457 and 9 rows across the four real accounts, every
#: `#`-led name among 202,890 a divider. The other three are the simulator's divider shapes,
#: seen on no real account here (dev/changelog/1276).
DEFAULT_NAME_GLOBS = ('##*##', '♬♬*♬♬', '==*==', '--*--', '[*][*]*[*][*]')

#: What `set_hidden_override()` will accept, and what each value means.
OVERRIDE_VALUES = {
    None: 'follow the rules',
    True: 'always hidden',
    False: 'always shown',
}


# ---------------------------------------------------------------------------
# The one recompute
# ---------------------------------------------------------------------------

def protection_expr():
    """"Is this channel protected from being hidden" - in the TV Guide, or in any group.

    A guide row belonging to a GROUP this channel is a member of does not appear here and
    does not need to: the membership itself already protects the channel.
    """
    return or_(Channel.in_guide.is_(True), duplicate_streams.in_any_group_expr())  # guide-flag-read-ok: own row OR any membership, per the docstring


@dataclass(frozen=True)
class ResolvedRules:
    """The rule set, reduced to what a SQL predicate over `channels` needs.

    Category rules arrive here already resolved into concrete `(account_id, category_name)`
    pairs, which is the whole point of the type: the expensive half of a category rule is
    deciding which of the 1,719 categories it matches, and doing that once per pass instead
    of once per channel row is the ordering decision the module docstring records.

    A pair's `account_id` may be None, meaning "this category name, on any account" - that is
    how a global exact pick is spelled. Glob pairs always carry a concrete account, because
    they were read back out of the channel table.
    """
    category_glob_pairs: frozenset = field(default_factory=frozenset)
    category_exact_pairs: frozenset = field(default_factory=frozenset)
    #: `(account_id_or_None, pattern)` - matched against `Channel.name` in the UPDATE itself,
    #: since there is no smaller list than the channel table to match a channel name against.
    name_globs: tuple = ()


def load_rules(enabled_only=True) -> list:
    """Every hide rule, oldest first. `enabled_only` is what the materializer wants; the
    stats refresh and the API want the disabled ones too, since a disabled rule still gets to
    say what it would hide."""
    q = ChannelHideRule.query
    if enabled_only:
        q = q.filter(ChannelHideRule.enabled.is_(True))
    return q.order_by(ChannelHideRule.id).all()


def _scope_terms(channel_ids=None, account_id=None) -> list:
    """The WHERE terms that narrow a pass to part of the channel table. Shared by the UPDATE
    and by the category resolution, so a scoped pass never resolves categories it cannot
    reach - which is what keeps a guide toggle off the full-table scan."""
    terms = []
    if channel_ids is not None:
        terms.append(in_ids(Channel.id, channel_ids))
    if account_id is not None:
        terms.append(Channel.account_id == int(account_id))
    return terms


def resolve_rules(rules=None, scope_terms=()) -> ResolvedRules:
    """Turn rule rows into `ResolvedRules`, resolving category GLOBs against the category
    list rather than against the channel table.

    One query, whatever the rule count: a CTE over `SELECT DISTINCT account_id,
    category_name` with every category pattern OR'd against it. Measured on the live
    database (136,940 channels, 1,719 categories): 0.242s for ten patterns through the CTE
    against 0.440s for the same ten asked one at a time, and a name GLOB - which has no
    smaller list to run against - costs 0.088s per pattern on its own.

    Exact picks need no query at all: the pattern IS the category name, so the pair is the
    rule row.
    """
    rules = load_rules() if rules is None else list(rules)
    glob_rules = [r for r in rules if r.target == HIDE_TARGET_CATEGORY_GLOB]
    exact_pairs = frozenset(
        (r.account_id, r.pattern) for r in rules if r.target == HIDE_TARGET_CATEGORY_EXACT)
    name_globs = tuple(
        (r.account_id, r.pattern) for r in rules if r.target == HIDE_TARGET_NAME_GLOB)

    glob_pairs = frozenset()
    if glob_rules:
        cats = (select(Channel.account_id, Channel.category_name)
                .where(Channel.category_name.isnot(None), *scope_terms)
                .distinct().cte('hide_rule_categories'))
        terms = []
        for rule in glob_rules:
            term = cats.c.category_name.op('GLOB')(rule.pattern)
            if rule.account_id is not None:
                term = and_(cats.c.account_id == rule.account_id, term)
            terms.append(term)
        rows = db.session.execute(
            select(cats.c.account_id, cats.c.category_name).where(or_(*terms))).all()
        glob_pairs = frozenset((row[0], row[1]) for row in rows)

    return ResolvedRules(category_glob_pairs=glob_pairs, category_exact_pairs=exact_pairs,
                         name_globs=name_globs)


def _pairs_predicate(pairs):
    """`(account_id, category_name)` pairs as one predicate, grouped so each account's names
    ride in a single IN list.

    The IN lists are bounded by the number of distinct (account, category) pairs that exist -
    1,902 on the live database against SQLite's 32,766 bind-variable ceiling, and that is the
    worst case where every category is hidden on every account. An `account_id` of None means
    the name matches on any account.
    """
    if not pairs:
        return db.false()
    by_account = {}
    for account_id, category_name in pairs:
        by_account.setdefault(account_id, set()).add(category_name)
    terms = []
    for account_id in sorted(by_account, key=lambda a: (a is not None, a)):
        names = sorted(by_account[account_id])
        term = Channel.category_name.in_(names)
        if account_id is not None:
            term = and_(Channel.account_id == account_id, term)
        terms.append(term)
    return or_(*terms)


def _name_globs_predicate(name_globs):
    """The name patterns as one predicate. Evaluated per channel row because a channel name
    has no smaller list to be matched against - unlike a category, which has 1,719."""
    if not name_globs:
        return db.false()
    terms = []
    for account_id, pattern in name_globs:
        term = Channel.name.op('GLOB')(pattern)
        if account_id is not None:
            term = and_(Channel.account_id == account_id, term)
        terms.append(term)
    return or_(*terms)


def _rule_predicates(resolved: ResolvedRules):
    """The three rule sources as three predicates, in resolution order. Separate rather than
    pre-OR'd because `hidden_reason` has to name WHICH one answered."""
    return (_pairs_predicate(resolved.category_glob_pairs),
            _pairs_predicate(resolved.category_exact_pairs),
            _name_globs_predicate(resolved.name_globs))


def _wants_hidden_expr(resolved: ResolvedRules):
    """"Does any source say hide this channel", before protection is considered.

    The human's override is source 4 and wins in both directions: True hides whatever the
    rules say, False shows whatever they say, and only NULL - "follow the rules" - lets
    sources 1-3 be consulted at all.
    """
    cat_glob, cat_exact, name_glob = _rule_predicates(resolved)
    return or_(Channel.hidden_override.is_(True),
               and_(Channel.hidden_override.is_(None),
                    or_(cat_glob, cat_exact, name_glob)))


def _reason_expr(resolved: ResolvedRules):
    """Which source's name goes in `hidden_reason`.

    The override comes first because it wins, not because it is source 4: its second case
    catches a force-SHOWN channel, whose reason is NULL even though a rule matches it -
    saying "hidden by a category rule" about a channel sitting in plain sight is exactly the
    kind of number a user cannot explain. The three rule cases then run in resolution order.
    """
    return case(
        (Channel.hidden_override.is_(True), HIDE_REASON_MANUAL),
        (Channel.hidden_override.isnot(None), null()),
        *[(pred, reason) for pred, reason in zip(
            _rule_predicates(resolved),
            (HIDE_REASON_CATEGORY_GLOB, HIDE_REASON_CATEGORY_EXACT, HIDE_REASON_NAME_GLOB))],
        else_=null())


#: The most rows a whole-table pass re-ranks by id (duplicate_streams.rerank()); past it the
#: pass runs the whole-table recompute instead.
RERANK_MAX = 5000


def recompute(channel_ids=None, account_id=None, resolved=None) -> int:
    """Rewrite `hidden` / `hidden_reason` / `hidden_deferred` from the sources, drop the EPG
    entries of whatever is hidden afterwards, and refresh `Account.hidden_channel_count` for
    every account this pass touched. The ONE writer of those three columns - and, because
    hidden_channel_count is nothing but a count of `hidden`, refreshing it anywhere else would
    be a second writer of a fact this function already owns.

    The EPG delete rides here rather than at the doors that hide things - see
    `purge_hidden_epg()` for why - so a channel being hidden and its guide data going away
    are one transaction with no ordering to get wrong.

    `channel_ids` scopes the pass to the channels whose inputs just moved and `account_id`
    scopes it to one account (what a sync wants, where an id list would be 12,696 long);
    both None recomputes the whole table. Returns the number of rows whose answer moved.

    `resolved` is a `ResolvedRules` the caller already built - pass it only when it was
    resolved over a scope at least as wide as this call's, since a narrower resolution has
    categories missing from it and would silently un-hide rows. Omitted, it is resolved here
    against this call's own scope.

    Takes no admission ticket. This is the small, hot half - a guide toggle or a group
    membership moving - and it runs inside the caller's request. `materialize()` is the
    ticketed whole-table entry point.

    **One statement, no batching.** The whole pass is a single UPDATE, so there is no state
    in which some rows are answered against the new inputs and some against the old - which
    is what would otherwise need an obligation ledger to survive a crash, and would make
    "the column is set, so the pass must have run" a lie a resumed run could believe.

    Does NOT commit: the caller owns the commit, so the whole read-modify-write - moving the
    input and rewriting the cache - stays inside one `retry_on_locked` unit. Same convention
    as `channel_groups.set_participation()` and `database.add_recording_event()`.

    Rows are updated in bulk with `synchronize_session=False`, so any `Channel` the caller is
    already holding carries a stale `hidden` until the commit expires it. Read the new value
    after committing, never before.
    """
    # The inputs are routinely pending ORM changes made moments ago by the caller - a guide
    # row just dropped, an override just set. This pass reads them in SQL, so they have to be
    # on the connection before it runs. Explicit rather than leaning on autoflush: whether a
    # given statement autoflushes is a detail of how it was built, and getting it wrong here
    # is silent - the pass succeeds and answers against the previous state.
    db.session.flush()

    if channel_ids is not None:
        channel_ids = {int(cid) for cid in channel_ids}
        if not channel_ids:
            return 0
    scope_terms = _scope_terms(channel_ids, account_id)
    if resolved is None:
        resolved = resolve_rules(scope_terms=scope_terms)

    protected = protection_expr()
    wants = _wants_hidden_expr(resolved)
    hidden = case((and_(wants, not_(protected)), True), else_=False)
    deferred = case((and_(wants, protected), True), else_=False)
    reason = _reason_expr(resolved)

    # Only the rows whose answer moves are written. Rewriting all 262,909 rows of the dev
    # copy to the values they already held took 4.5 s and a 4 s commit for a rule hiding 105
    # channels, all of it holding the write lock (dev/changelog/1946); asked of every row and
    # written to few, the pass is still one statement over one state of the inputs.
    stmt = update(Channel).values(
        hidden=hidden, hidden_deferred=deferred, hidden_reason=reason,
    ).where(or_(Channel.hidden.is_distinct_from(hidden),
                Channel.hidden_deferred.is_distinct_from(deferred),
                Channel.hidden_reason.is_distinct_from(reason)))
    if scope_terms:
        stmt = stmt.where(*scope_terms)
    moved = [cid for (cid,) in db.session.execute(
        stmt.returning(Channel.id).execution_options(synchronize_session=False))]
    changed = len(moved)
    purge_hidden_epg(scope_terms)
    if moved:
        # A stream another row still shows keeps its guide, and that guide is resolved from
        # the rows that are visible: it is chosen again once this has committed
        # (dev/changelog/2144).
        from . import epg_sources
        epg_sources.owe_resolve_for_shared_rows(moved)
    # `hidden` is the top rung of the duplicate keep rule, and this bulk write is one the
    # session's after-flush re-rank never sees. A scoped pass re-ranks its own channels'
    # clusters. A whole-table pass re-ranks the clusters of the rows whose answer moved, an
    # index seek each, where the whole-table recompute took 2 s (dev/changelog/1946); past
    # RERANK_MAX rows it runs that recompute instead. An account's pass is always followed by
    # the recompute (a sync runs it after its upserts).
    if channel_ids is not None:
        duplicate_streams.rerank(channel_ids)
    elif account_id is None and changed > RERANK_MAX:
        duplicate_streams.recompute()
    elif account_id is None and changed:
        duplicate_streams.rerank(moved)

    # Which accounts this pass could have moved the hidden count for, account_id's own
    # column never changes so this is exactly as safe to read after the UPDATE as before it.
    if account_id is not None:
        touched_account_ids = [int(account_id)]
    elif channel_ids is not None:
        touched_account_ids = [
            row[0] for row in db.session.query(Channel.account_id)
            .filter(in_ids(Channel.id, channel_ids)).distinct().all()]
    else:
        touched_account_ids = None   # whole table: every account
    refresh_hidden_channel_counts(touched_account_ids)
    return changed


def refresh_hidden_channel_counts(account_ids=None) -> None:
    """Refresh `Account.hidden_channel_count` from `Channel.hidden` right now, for the given
    accounts or every account when `account_ids` is None.

    One UPDATE with a correlated subquery per account row - never a Python per-account loop -
    so it costs the same whether it is following a single-channel hand-hide or a whole-table
    rule materialize. Called from `recompute()` itself so the two numbers move together; the
    one other caller is the missing-channel sweep, which deletes hidden rows outright without
    going through `recompute()` at all (app/routes/channels.py `missing_delete`).

    Does NOT commit - the caller owns the commit, same convention as `recompute()`.
    """
    if account_ids is not None and not account_ids:
        return
    stmt = update(Account).values(
        hidden_channel_count=(
            select(func.count(Channel.id))
            .where(Channel.account_id == Account.id, Channel.hidden.is_(True))
            .scalar_subquery()))
    if account_ids is not None:
        stmt = stmt.where(Account.id.in_(set(account_ids)))
    db.session.execute(stmt.execution_options(synchronize_session=False))


def fold_changed(stats: dict) -> int:
    """Ask the hide pass again about the rows provider_channels.assign() just moved onto, or
    off, a stream a channel group holds (`stats`, its return). Membership protects every
    account's row of a member's stream and is asked through the provider channel, which a
    row a sync inserted does not name until the fold has run - after the sync's own hide
    pass (dev/changelog/2145). Called by duplicate_streams.recompute() in its transaction;
    no commit. Returns how many rows were asked about."""
    moved = stats.get('moved_rows') or {}
    if not moved:
        return 0
    held = set(db.session.execute(
        select(ChannelGroupMember.provider_channel_id).distinct()).scalars())
    rows = [cid for cid, (old, new) in moved.items() if old in held or new in held]
    if rows:
        recompute(rows)
    return len(rows)


def purge_hidden_epg(scope_terms=()) -> int:
    """Delete the EPG entries of the provider channels that have no visible row right now.
    Returns the row count.

    Runs inside `recompute()`'s own statement pair rather than as a hook of its own, and that
    placement is the point: a channel can transition to hidden through four different doors
    (a rule saved, a hand-hide, a sync, a guide row or group membership going away that
    releases a deferred hide), and a delete hung off any subset of them is a delete that a
    fifth door skips. There is exactly one writer of `hidden`, so putting the delete beside
    it makes "hidden" and "carries no EPG" the same transaction.

    **A recompute from the top, never a decrement.** It asks which channels are hidden NOW
    rather than which ones just changed, so running it twice is a no-op and a retry that
    re-runs the whole closure cannot double anything - the shape CLAUDE.md's "already done is
    a fact you recorded" rule demands of anything re-entered after a crash.

    A subquery rather than a materialized id list: SQLITE_MAX_VARIABLE_NUMBER is 32,766 and a
    realistic rule set hides ~62,000 channels, double the ceiling (dev/docs/BUGS.md
    2026-08-15).

    Un-hiding does NOT bring the entries back - nothing here restores them, and the next sync
    for that account is what refills the guide. That gap is disclosed rather than papered
    over: `hide_state()` carries the sentence and the channel page renders it.
    """
    # A guide is its provider channel's (dev/changelog/2039), so it goes only when no row
    # of the stream is visible any more: hiding one account's copy of a channel another
    # account still shows deletes nothing. A channel that keeps a visible row keeps its
    # guide, chosen again from the rows still visible once the pass has committed
    # (recompute() owes it, dev/changelog/2144).
    shown = aliased(Channel)
    dark = select(Channel.provider_channel_id).where(
        Channel.hidden.is_(True), Channel.provider_channel_id.isnot(None),
        ~select(shown.id).where(shown.provider_channel_id == Channel.provider_channel_id,
                                shown.hidden.is_(False)).exists())
    if scope_terms:
        dark = dark.where(*scope_terms)
    result = db.session.execute(
        delete(EPGEntry).where(EPGEntry.provider_channel_id.in_(dark))
        .execution_options(synchronize_session=False))
    # Both tables, and the derived pointer with them: a channel with no visible row has no
    # guide from any source (DESIGN-epg-sources.md §11). The next import re-resolves it once
    # a row is shown again. A person's keys and override are theirs and stay.
    db.session.execute(
        delete(EpgAlternateEntry).where(EpgAlternateEntry.provider_channel_id.in_(dark))
        .execution_options(synchronize_session=False))
    db.session.execute(
        delete(EpgChannelStretch).where(EpgChannelStretch.provider_channel_id.in_(dark))
        .execution_options(synchronize_session=False))
    db.session.execute(
        # provider-channel-write-ok: the guide's derived first source, cleared with its listings
        update(ProviderChannel).where(ProviderChannel.id.in_(dark),
                                      ProviderChannel.epg_source_id.isnot(None))
        .values(epg_source_id=None).execution_options(synchronize_session=False))
    return result.rowcount or 0


@dataclass(frozen=True)
class MaterializeResult:
    """What a materialize attempt did. `granted` False means it never ran and `reason` names
    what blocked it, in admission's own prose - ready to hand straight to a surface."""
    granted: bool
    rows: int = 0
    reason: str = ''


def materialize(label: str, channel_ids=None, account_id=None,
                force=False) -> MaterializeResult:
    """Recompute the hidden answer over a whole table (or a whole account) and commit it,
    holding an admission ticket for the duration.

    The ticketed entry point, and the only one: this is bulk work over 136,940 rows, so it
    asks `admission.try_start()` rather than checking whether anything else is running and
    then starting - the check-then-act shape that lost a real race (dev/changelog/679).

    `force=True` registers unconditionally, for work that is the tail of an already-admitted
    run: an account sync calls this between its channel upsert and its EPG import, and being
    refused by its own sync ticket would be absurd.

    Two commits, so two separately-retried closures rather than one decorator over both: a
    retry re-runs its whole closure from the top, and both of these are recomputes rather
    than increments, so re-running either is a no-op rather than a doubled number.

    A refusal is returned, never raised and never swallowed - the caller routes it to a
    surface and queues a retry. Nothing is lost by one: the rules are already committed, so
    a later pass reaches the same answer.
    """
    ticket = admission.try_start(admission.KIND_HIDING, label, force=force)
    if not ticket.granted:
        return MaterializeResult(granted=False, reason=ticket.reason)
    try:
        @retry_on_locked()
        def _recompute_and_commit():
            n = recompute(channel_ids=channel_ids, account_id=account_id)
            if channel_ids is None:
                # A lineup's entries are hidden by the same rules (dev/changelog/2046).
                from . import provider_lineups
                provider_lineups.apply_hide_rules(account_id=account_id)
            db.session.commit()
            return n

        rows = _recompute_and_commit()
        refresh_rule_stats_and_commit()
        from sqlalchemy.exc import SQLAlchemyError
        from . import epg_sources
        try:
            epg_sources.settle_owed_guides()
        except SQLAlchemyError:
            # The pass itself is committed. The guides stay owed and the next import or
            # start chooses them.
            db.session.rollback()
            log.warning('Hide rules: the guides of streams a row was hidden on or shown on '
                        'again could not be chosen again now and stay owed', exc_info=True)
        return MaterializeResult(granted=True, rows=rows)
    finally:
        admission.release(ticket)


def apply_default_rules() -> None:
    """Discharge migration 98's obligation: hide what the default rules it just wrote match.

    A rule hides nothing until a recompute runs, and on an existing install the next one is
    whenever each account next syncs, so a divider would sit there for hours under a rule
    claiming to hide it. Run from create_app() before the scheduler starts, with no ticket for
    the same reason `duplicate_streams.backfill_fold()` takes none: nothing else is running.
    A recompute, and stamped in the same commit as the work, so a crash between the two
    re-runs it harmlessly."""
    from .migrations import _BF_DEFAULT_HIDE_RULES, finish_obligation, obligation_pending
    if not obligation_pending(_BF_DEFAULT_HIDE_RULES):
        return

    @retry_on_locked()
    def _apply_and_commit():
        recompute()
        refresh_rule_stats()
        finish_obligation(_BF_DEFAULT_HIDE_RULES)
        db.session.commit()

    _apply_and_commit()
    hidden = db.session.query(func.count(Channel.id)).filter(
        Channel.hidden_reason == HIDE_REASON_NAME_GLOB).scalar() or 0
    log.info('Default hide rules for provider divider rows applied: %d channel(s) now hidden '
             'by a name rule. Delete the rules on Hide Channels to list those rows again.', hidden)


def apply_lineup_heading_rule() -> None:
    """Discharge migration 229's obligation: hide the headings the default rule it wrote finds in
    the lineups already here, which would otherwise wait for each one's next refresh. Run from
    create_app() before the scheduler starts, with no ticket for the reason
    `apply_default_rules()` takes none, and stamped in the same commit as the work."""
    from .migrations import _BF_LINEUP_HEADING_RULE, finish_obligation, obligation_pending
    if not obligation_pending(_BF_LINEUP_HEADING_RULE):
        return
    from . import provider_lineups

    @retry_on_locked()
    def _apply_and_commit():
        n = provider_lineups.apply_hide_rules()
        finish_obligation(_BF_LINEUP_HEADING_RULE)
        db.session.commit()
        return n

    log.info("Default hide rule for repeated headings applied: %d line(s) of the lineups changed. "
             'Turn the rule off on Hide channels to list them again.', _apply_and_commit())


# ---------------------------------------------------------------------------
# What each rule matches, for the preview and for the per-rule stats
# ---------------------------------------------------------------------------

def match_predicate(target: str, pattern: str, account_id=None):
    """"Would a rule of this shape match this channel", as a predicate over `channels`.

    The per-row spelling of what `resolve_rules()` answers per category. The two are the same
    question - a channel's category matching a GLOB is the same fact as the channel's
    category being in the set of categories that GLOB matches - and they are spelled twice
    only because the materializer can afford to resolve categories once for the whole table
    while a preview of an unsaved pattern has no set to resolve into. That they agree is not
    left to argument:
    `tests/test_channel_hide_rules.py::PreviewAgreesWithTheMaterializerTests` asserts it.
    """
    if target == HIDE_TARGET_NAME_GLOB:
        term = Channel.name.op('GLOB')(pattern)
    elif target == HIDE_TARGET_CATEGORY_GLOB:
        term = Channel.category_name.op('GLOB')(pattern)
    elif target == HIDE_TARGET_CATEGORY_EXACT:
        term = Channel.category_name == pattern
    else:
        raise ValueError(f'unknown hide-rule target {target!r}')
    if account_id is not None:
        return and_(Channel.account_id == int(account_id), term)
    return term


def validate_pattern(target: str, pattern) -> str:
    """Check a target/pattern pair, returning the pattern to store. Raises ValueError.

    Deliberately does NOT strip whitespace: `DE: ` and `RO| ` are real category prefixes on
    real accounts here, and a trailing space is load-bearing in both. Only a genuinely empty
    pattern is refused, because "hides everything" is caught by counting what the rule
    matches rather than by guessing from its punctuation - `[a-zA-Z0-9]*` is as total as `*`
    and no syntax check would say so.
    """
    if target not in HIDE_TARGETS:
        raise ValueError(f'target must be one of {", ".join(HIDE_TARGETS)}')
    if not isinstance(pattern, str):
        raise ValueError('pattern must be a string')
    if not pattern:
        raise ValueError('pattern cannot be empty')
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError(f'pattern cannot be longer than {MAX_PATTERN_LENGTH} characters')
    if target == HIDE_TARGET_LINEUP_REPEAT:
        # isdecimal, and ASCII: int() would also read a superscript or another script's digits.
        text = pattern.strip()
        if not (text.isascii() and text.isdecimal() and len(text) <= 9 and int(text) >= 1):
            raise ValueError('The number of names must be a whole number, 1 or more.')
        return str(int(text))
    return pattern


def preview(target: str, pattern: str, account_id=None, sample_limit=20) -> dict:
    """What a rule would hide, without saving it.

    `*AR*` matches 13,920 channel names on this database, among them `INFOWARS TV`,
    `PARAMOUNT HD`, `HALLMARK HD` and `CBS CARDINALS PHOENIX AZ` - all of them legitimate
    input, none of them what the person typing it meant. That is the whole reason this
    exists, and why the UI does not let a pattern be saved before showing it.

    `hides_everything` is measured, not inferred: the rule matches every channel in its own
    scope. The save path refuses that without an explicit confirmation.
    """
    pattern = validate_pattern(target, pattern)
    if target == HIDE_TARGET_LINEUP_REPEAT:
        from . import lineup_headings
        return {'matched': 0, 'deferred': 0, 'hides_everything': False, 'sample': [],
                'headings': lineup_headings.preview(int(pattern))}
    matched = match_predicate(target, pattern, account_id)
    protected = protection_expr()

    scope = [] if account_id is None else [Channel.account_id == int(account_id)]
    scope_total = db.session.execute(
        select(func.count()).select_from(Channel).where(*scope)).scalar() or 0
    count, deferred = db.session.execute(
        select(func.count(),
               func.sum(case((protected, 1), else_=0))).select_from(Channel).where(matched)
    ).one()
    count = count or 0

    sample = db.session.execute(
        select(Channel.id, Channel.name, Channel.category_name, Channel.account_id)
        .where(matched).order_by(Channel.name, Channel.id).limit(sample_limit)).all()

    out = {
        'matched': count,
        'deferred': int(deferred or 0),
        'scope_total': scope_total,
        'hides_everything': bool(scope_total) and count >= scope_total,
        'sample': [{'id': r[0], 'name': r[1], 'category_name': r[2], 'account_id': r[3]}
                   for r in sample],
    }
    if target in (HIDE_TARGET_CATEGORY_GLOB, HIDE_TARGET_CATEGORY_EXACT):
        # Which categories it caught, not only which channels - the answer a person
        # reviewing a category pattern is actually reading.
        cats = db.session.execute(
            select(Channel.category_name).where(matched, Channel.category_name.isnot(None))
            .distinct().order_by(Channel.category_name).limit(sample_limit)).all()
        out['categories'] = [r[0] for r in cats]
    # A rule hides lineup lines too (provider_lineups.apply_hide_rules()), which are not
    # channel rows: a category only a lineup has would preview as "0 matched" without this.
    from . import provider_lineups
    out['lineups'] = provider_lineups.rule_preview(target, pattern, account_id)
    return out


def category_list(account_id=None) -> list:
    """Every provider category with its channel count, name-sorted, and whether an *enabled*
    category rule already hides it - the list a person picks categories out of, and the
    picker's own authority for what to leave off it.

    One GROUP BY (1,719 rows here) plus `resolve_rules()`'s one CTE - never a second GLOB
    matcher in Python. A category whose only rule is disabled is not hidden: `resolve_rules()`
    defaults to `load_rules(enabled_only=True)`, the same rule set `recompute()` acts on.
    """
    scope = [] if account_id is None else [Channel.account_id == int(account_id)]
    rows = db.session.execute(
        select(Channel.account_id, Channel.category_name, func.count())
        .where(Channel.category_name.isnot(None), *scope)
        .group_by(Channel.account_id, Channel.category_name)
        .order_by(Channel.category_name)).all()
    resolved = resolve_rules()
    exact_pairs, glob_pairs = resolved.category_exact_pairs, resolved.category_glob_pairs
    out = []
    for acc_id, category_name, count in rows:
        if (acc_id, category_name) in exact_pairs or (None, category_name) in exact_pairs:
            reason = HIDE_REASON_CATEGORY_EXACT
        elif (acc_id, category_name) in glob_pairs:
            reason = HIDE_REASON_CATEGORY_GLOB
        else:
            reason = None
        out.append({'account_id': acc_id, 'category_name': category_name, 'channel_count': count,
                    'hidden': reason is not None, 'hidden_reason': reason})
    return out


def refresh_rule_stats(rules=None) -> int:
    """Recount what each rule matches, and how much of that is being kept visible.

    A DISPLAY cache and nothing more - `Channel.hidden` is the authority for what is hidden,
    and this never writes it. A rule's count is what its own pattern matches, independently
    of every other rule and of anybody's override, because that is the question a person
    reading one line of a rule list is asking.

    Two scans for the whole rule set, not two per rule. Category counts come from one GROUP
    BY over `(account_id, category_name)` (0.310s measured, 1,902 groups), and every name
    pattern rides in a single scan carrying two `SUM(CASE ...)` columns each - 0.350s for ten
    patterns against 0.893s for the same ten asked separately. Disabled rules are counted
    too: a rule that is switched off still gets to say what it would hide.

    Each count is also kept per account in `account_counts`, so the page can answer "what
    does this rule hide on this account" (dev/changelog/1678). The category GROUP BY already
    carries the account; the name scan groups by it, one row per account where it gave one
    row, which took the six name rules on 179,221 channels from 0.19s to 0.25s.
    `match_count` / `deferred_count` are the sums.

    Does NOT commit - the caller owns the commit, same convention as `recompute()`.
    """
    rules = load_rules(enabled_only=False) if rules is None else list(rules)
    if not rules:
        return 0
    db.session.flush()
    now = datetime.utcnow()
    protected = protection_expr()

    category_rules = [r for r in rules
                      if r.target in (HIDE_TARGET_CATEGORY_GLOB, HIDE_TARGET_CATEGORY_EXACT)]
    per_category = {}
    if category_rules:
        rows = db.session.execute(
            select(Channel.account_id, Channel.category_name, func.count(),
                   func.sum(case((protected, 1), else_=0)))
            .where(Channel.category_name.isnot(None))
            .group_by(Channel.account_id, Channel.category_name)).all()
        per_category = {(r[0], r[1]): (r[2], int(r[3] or 0)) for r in rows}

    for rule in category_rules:
        if rule.target == HIDE_TARGET_CATEGORY_EXACT:
            names = {rule.pattern}
        else:
            # One indexed lookup per GLOB rule against the distinct category values. The
            # cold path can afford it, and it is what gives each rule its OWN count, which
            # the union `resolve_rules()` builds deliberately cannot.
            names = {row[0] for row in db.session.execute(
                select(Channel.category_name)
                .where(Channel.category_name.op('GLOB')(rule.pattern)).distinct()).all()}
        by_account = {}
        for (account_id, category_name), (count, prot) in per_category.items():
            if category_name not in names:
                continue
            if rule.account_id is not None and account_id != rule.account_id:
                continue
            got = by_account.setdefault(account_id, [0, 0])
            got[0] += count
            got[1] += prot
        _store_counts(rule, by_account, now)

    name_rules = [r for r in rules if r.target == HIDE_TARGET_NAME_GLOB]
    if name_rules:
        columns = []
        for rule in name_rules:
            matched = match_predicate(rule.target, rule.pattern, rule.account_id)
            columns.append(func.sum(case((matched, 1), else_=0)))
            columns.append(func.sum(case((and_(matched, protected), 1), else_=0)))
        rows = db.session.execute(
            select(Channel.account_id, *columns).group_by(Channel.account_id)).all()
        for i, rule in enumerate(name_rules):
            by_account = {}
            for row in rows:
                count, prot = int(row[1 + i * 2] or 0), int(row[2 + i * 2] or 0)
                if count:
                    by_account[row[0]] = [count, prot]
            _store_counts(rule, by_account, now)

    return len(rules)


def _store_counts(rule, by_account, now):
    """Write one rule's per-account counts and the totals they sum to. An account the rule
    matches nothing on is left out of `account_counts`, and reads back as zero."""
    kept = {account_id: pair for account_id, pair in by_account.items() if pair[0]}
    rule.match_count = sum(pair[0] for pair in kept.values())
    rule.deferred_count = sum(pair[1] for pair in kept.values())
    rule.account_counts = json.dumps({str(a): kept[a] for a in sorted(kept)})
    rule.counted_at = now


def refresh_rule_stats_and_commit() -> None:
    """`refresh_rule_stats()` in a retried unit of its own, for a caller whose channel table
    just changed under the rules: a pass, a sync, a bulk channel or account delete.

    The counts follow the channel table, not the rules, so every door that adds or removes
    channels owes a recount. A sync that skipped it left a new install's rules at "Matches 0"
    beside "Hidden now 3", because the last count ran at startup over an empty table
    (dev/docs/BUGS.md 2026-10-26 08:57:25 AM)."""
    @retry_on_locked()
    def _refresh_and_commit():
        refresh_rule_stats()
        db.session.commit()

    _refresh_and_commit()


def backfill_rule_account_counts() -> None:
    """Discharge migration 143's obligation: count every rule by account, so the Hide Channels
    page has a number for an account the moment the column exists rather than at each
    account's next sync. Run from create_app() before the scheduler starts, with no ticket for
    the reason `apply_default_rules()` takes none. A recount, stamped in the same commit as
    the work, so a crash between the two re-runs it harmlessly."""
    from .migrations import (_BF_HIDE_RULE_ACCOUNT_COUNTS, finish_obligation,
                             obligation_pending)
    if not obligation_pending(_BF_HIDE_RULE_ACCOUNT_COUNTS):
        return

    @retry_on_locked()
    def _count_and_commit():
        n = refresh_rule_stats()
        finish_obligation(_BF_HIDE_RULE_ACCOUNT_COUNTS)
        db.session.commit()
        return n

    n = _count_and_commit()
    log.info('Counted %d hide rule(s) by account for the Hide Channels page.', n)


# ---------------------------------------------------------------------------
# The one writer of the human's answer
# ---------------------------------------------------------------------------

def set_hidden_override(channel, value, surface='channel_page', extra=None) -> bool:
    """Move one channel's hide/show override and log the move.

    THE only writer of `Channel.hidden_override`, and reached only from a human action: it
    stores the user's answer to a judgment call, so CLAUDE.md's participation-switch rule
    applies to it directly - no background job, sweep or reconcile pass may write it. A
    channel that a rule matches is filtered where channels are offered, never force-hidden
    here, which is what lets it become visible again on its own when the rule changes.

    `value` is True (always hide), False (always show), or None (follow the rules). `extra` adds
    to the event's extra_data, as a hide from the stop-using dialog says why (dev/changelog/1889).

    Mutates and adds the `ChannelEvent` without committing, and does NOT recompute - the
    caller does both, so one `retry_on_locked` unit covers the input and the cache together.
    Returns True when the override moved, False for a no-op: a switch that did not move is
    not something that happened, and logging it would fill the Activity Timeline with lines
    saying nothing changed.

    `tests/test_static_invariants.py::HideOverrideWriteBypassTests` is what keeps there being
    one writer, rather than this docstring.
    """
    # `is`, not `in`: True and 1 hash equal, so a membership test would quietly accept an
    # int and store it in a column three other functions read as a tri-state.
    if not any(value is v for v in OVERRIDE_VALUES):
        raise ValueError(f'hidden_override must be True, False or None, not {value!r}')
    was = channel.hidden_override
    if was is not None:
        was = bool(was)   # SQLite hands back 0/1 on a row loaded from a raw INSERT
    if was is value:
        return False
    channel.hidden_override = value  # hide-override-write-ok: the canonical writer
    detail = (f'Hide override set to "{OVERRIDE_VALUES[value]}" by hand '
              f'(was "{OVERRIDE_VALUES[was]}")')
    db.session.add(ChannelEvent(
        channel_id=channel.id, event_type=CHANNEL_HIDE_OVERRIDE_CHANGED, detail=detail,
        extra_data=json.dumps({'old': was, 'new': value, 'source': 'user',
                               'surface': surface, **(extra or {})})))
    return True


# ---------------------------------------------------------------------------
# The display answer
# ---------------------------------------------------------------------------

def hide_state(channel, in_group=False, epg_gap=False) -> dict:
    """What a surface should say about this channel's hidden state.

    A pure function of what it is handed - no config, no queries, no ORM navigation - so a
    template or a row builder may call it once per row without turning a page into per-row
    I/O. `in_group` is the caller's precomputed "this channel is in at least one channel
    group", hoisted per request rather than looked up here.

    `epg_gap` is likewise precomputed: "this channel is visible, has a key into a source its
    account reads (epg_sources.keyed_channel_ids(), never the tvg-id alone), and holds no EPG
    entries at all". Hiding a channel deletes its entries and un-hiding does not bring
    them back, so a just-un-hidden channel has an empty guide until its account next syncs,
    and saying nothing about that would leave the user reading an empty guide row as a broken
    channel (dev/changelog/781). Reported as a fact rather than a sentence because the
    sentence needs the account's next sync time rendered in the user's timezone, which is
    exactly the config read this function must not do.

    Keys: `hidden` (the effective answer), `deferred`, `override`, `reason`, `epg_gap`,
    `protected_by` ('guide', 'group', 'both' or ''), and `label` - the one sentence every
    surface shows, built here so no template re-derives it.
    """
    hidden = bool(channel.hidden)
    deferred = bool(channel.hidden_deferred)
    override = channel.hidden_override
    reason = channel.hidden_reason or None

    in_guide = bool(channel.in_guide)
    protected_by = ('both' if in_guide and in_group
                    else 'guide' if in_guide
                    else 'group' if in_group
                    else '')

    if deferred:
        because = {'both': 'it is in the TV Guide and in a merged channel',
                   'guide': 'it is in the TV Guide',
                   'group': 'it is in a merged channel'}.get(protected_by, 'it is protected')
        label = f'Hidden. Kept visible because {because}.'
    elif hidden:
        label = f'Hidden - {HIDE_REASON_LABELS.get(reason, "a rule matched it")}.'
    elif override is False:
        label = 'Always shown. Rules cannot hide this channel.'
    else:
        label = ''

    return {'hidden': hidden, 'deferred': deferred, 'override': override, 'reason': reason,
            'protected_by': protected_by, 'label': label, 'epg_gap': bool(epg_gap)}


def channels_in_any_group(channel_ids) -> set:
    """The subset of `channel_ids` that hold at least one group membership - one query, for
    a caller that is about to ask `hide_state()` about several channels."""
    ids = sorted({int(cid) for cid in channel_ids})
    if not ids:
        return set()
    # Any account's row of a member's stream: the answer duplicate_streams.
    # in_any_group_expr() gives in SQL.
    rows = db.session.execute(
        select(Channel.id).where(
            in_ids(Channel.id, ids),
            Channel.provider_channel_id.in_(select(ChannelGroupMember.provider_channel_id))
        )).all()
    return {row[0] for row in rows}
