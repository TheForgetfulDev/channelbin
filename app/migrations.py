"""Versioned schema migration runner.

The authoritative schema version stamp is SQLite's `PRAGMA user_version` (0 = pre-versioning
DB); the schema_migrations table (see database.SchemaMigration) is an audit log only.
Division of labor with db.create_all():

- New tables: define the model in database.py - create_all() (which runs before
  run_migrations()) creates any table that doesn't exist. No migration step needed.
- Everything else (ALTER/ADD COLUMN, drops, renames, data transforms, backfills): append one
  entry to SCHEMA_MIGRATIONS with the next integer version. Steps run in order at startup,
  each stamped into user_version as it commits, and are never edited once shipped.

Steps should still be written in the idempotent guarded style (check PRAGMA table_info before
ALTER) as defense in depth - the version stamp provides ordering and skip logic, idempotency
is the safety net if a step is interrupted between its own commit and the stamp.

A step that backfills data behind a column it just added gates that backfill on the backfill
ledger below, never on "did I add the column just now" - see that section's comment for why
the second one silently loses data on an interrupted upgrade (dev/changelog/686).

An INSERT inside a step runs against a table of unknown vintage, because create_all() builds
any table that does not exist yet in the CURRENT model's shape before the runner starts. So a
step's column list has to be derived from PRAGMA table_info rather than frozen at the time the
step was written: name a column a later model dropped and the step dies with "no such column"
on a table create_all() just built, omit a NOT NULL column a later model added (SQLAlchemy's
default= is Python-side and never becomes a SQL DEFAULT) and it dies on the constraint. Both
abort startup with no way past them short of a code change. _m004_unify_guide_health_checks
carries the worked example (dev/changelog/687).

The second of those two is closed from the other end as well: an ADD COLUMN here that carries
a SQL DEFAULT must be matched by an equal server_default on the model column, so the fresh
build and the migrated database end up with the same DDL rather than only the migrated one
carrying the DEFAULT. Adding the column without it fails
tests/test_static_invariants.py::MigrationServerDefaultParityTests (dev/changelog/690).

"Never edit a shipped step" has exactly one exception, and it is narrow: an edit is allowed
when it cannot change the outcome for a database that already crossed the step. A stamped DB
never runs the step again, so a change to how the step recovers from its own interruption is
invisible to every already-migrated install and only reaches DBs still below that version.
Anything that would make a crossed DB's data different from what the shipped step produced is
a new step at the next version, not an edit.

A step that calls current application code extends that rule outward, because the step's own
source is then no longer the whole of what it does - editing the callee edits the step. This
is allowed in exactly one case: when the step's output is *defined* as "whatever the current
code would produce," not merely when the current code happens to compute the right answer
today. url_normalizable is defined as accounts.url_is_normalizable(url), and the search
indexes are defined as whatever search_index.py currently builds, so a step that froze an era
copy of either would stamp a value the running app then disagrees with - the pinned version
is the bug, not the fix. A value that must instead be reproducible after the fact has to have
its logic written inside the step. _m004 is the one dependency of a different kind: it reads
legacy channel_testing keys out of config.yaml, which is input state like the database rather
than code (dev/changelog/688).

Two consequences for whoever edits such a callee. Its output for databases that have not
crossed the step yet is part of the change, and is usually fine under the definition above -
but it must still leave the step *runnable* against a table of the vintage that step meets,
which is the failure mode that actually breaks a startup rather than merely moving a value.
_ensure_search_index_shape is the in-tree mitigation: it exists solely so three shipped steps
can keep calling the current rebuild SQL against an older-shaped chan_prog. The current
callees are enumerated in tests/test_migrations_runner.py::CurrentCodeDependencyTests, which
fails when a new step reaches for app code without being declared there.

Rollback posture: there are no down-migrations. Before any pending step runs, the DB is
snapshotted via VACUUM INTO (config: database.pre_migration_backup / backup_dir /
migration_backups_keep, the last two read through config.db_backup_dir so the snapshots
belong to the database being migrated); recovery = stop the app, restore that snapshot over
dvr.db (removing
any -wal/-shm files), and run the matching older code.

Startup-only and single-threaded, so commits here deliberately skip retry_on_locked - no
concurrent writer exists yet (same exemption as _seed_default_tags in app/__init__.py).
"""
import glob
import logging
import os
import re
import shutil
import time
from datetime import datetime

from . import db
from .version import __version__

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Backfill obligation ledger
# ---------------------------------------------------------------------------
#
# A step that adds a column and then populates it has to commit the ADD COLUMN first: an ORM
# backfill opens its own connection and would deadlock against this one's open write
# transaction, and a chunked backfill commits as it goes. That leaves a window - crash after
# the column commit but before the version stamp - in which the retry finds the column
# already present.
#
# Gating the backfill on "did I add this column just now" reads that state as "already done",
# skips the backfill for good, and stamps the version, so nothing ever revisits it: the column
# exists, its data is wrong, and no log line or alert says so. That is the silent partial
# failure this app exists to refuse, and it is why the obligation is written to the database
# instead of inferred from the schema.
#
# The obligation is committed BEFORE the ALTER it belongs to, so the only crash window puts a
# pending obligation next to a column that does not exist yet - which the retry handles - and
# never a column with no obligation. It is cleared only once the backfill has finished.
#
# The ledger is a plain table with no ORM model on purpose: migration steps also run against
# bare scratch connections that carry nothing create_all() built (tests/test_migrations_runner.py),
# so the facility has to create its own storage wherever it is used.
#
# A backfill reached through this ledger may be re-run from the top after a partial attempt,
# so each one must be a recompute rather than an increment. _backfill_health_scores is the
# one that needed changing to satisfy that - see its own docstring.

_BACKFILL_LEDGER_DDL = (
    'CREATE TABLE IF NOT EXISTS migration_backfills ('
    ' name TEXT PRIMARY KEY,'
    ' registered_at DATETIME NOT NULL,'
    ' completed_at DATETIME)'
)

# Ledger names are the stored contract - a rename orphans a pending obligation on any DB that
# is mid-upgrade, so append new ones rather than re-spelling these.
_BF_URL_NORMALIZATION = 'm001.url_normalization'
_BF_DUPLICATE_FLAGS = 'm001.duplicate_flags'
_BF_HEALTH_SCORES = 'm001.health_scores'
_BF_URL_NORMALIZABLE = 'm024.url_normalizable'
_BF_FAILURE_STREAK = 'm026.consecutive_test_failures'
_BF_SEGMENT_CHANNEL = 'm032.segment_channel_id'
_BF_SYNC_LOG_SKIP_COUNTS = 'm051.sync_log_skip_counts'
_BF_ANALYSIS_COMPLETED = 'm057.analysis_completed_at'
#: Not a column backfill - an obligation to repair channel health scores that a repeated
#: analysis phase double-counted, discharged by health_recompute.repair_duplicated_capture_
#: corrections() from create_app() once the ORM is available. The ledger is used for the
#: same reason a column backfill uses it: the obligation is committed before the work, so
#: an interrupted repair is retried rather than inferred complete (dev/changelog/951).
_BF_DUPLICATE_CAPTURE_CORRECTIONS = 'm057.duplicate_capture_corrections'
_BF_EPG_SOURCES = 'm072.epg_sources'
#: The global tag-cleanup lists copied onto every profile that already set its own template,
#: so no existing profile's filenames change the moment its cleanup stops being the global
#: one. The lists live in config.yaml, which a migration step has no business reading, so
#: accounts.backfill_profile_filename_cleanup() discharges it from create_app() with the cfg
#: create_app() already holds (dev/changelog/1161).
_BF_PROFILE_FILENAME_CLEANUP = 'm083.profile_filename_cleanup'
_BF_PROVIDER_STREAM_ID = 'm087.provider_stream_id'
#: Discharged by duplicate_streams.backfill_fold() from create_app(): the fold's ranking
#: reads config, and a step does not.
_BF_DUPLICATE_FOLD = 'm088.duplicate_fold'
_BF_ACCOUNT_STREAM_HOST = 'm089.account_stream_host'
#: Discharged by channel_hiding.apply_default_rules() from create_app(): the hidden answer is
#: written by channel_hiding.recompute() alone, which is ORM code a step cannot call.
_BF_DEFAULT_HIDE_RULES = 'm098.default_hide_rules'
#: Discharged by channel_hiding.backfill_rule_account_counts() from create_app(): the counts
#: are refresh_rule_stats(), which is ORM code a step cannot call.
_BF_HIDE_RULE_ACCOUNT_COUNTS = 'm143.hide_rule_account_counts'
#: Discharged by channel_hiding.apply_lineup_heading_rule() from create_app(): which lines are
#: headings is asked by app/lineup_headings.py, which is ORM code a step cannot call.
_BF_LINEUP_HEADING_RULE = 'm229.lineup_heading_rule'
_BF_PROVIDER_EPG_ORDER = 'm148.provider_epg_order'
#: Discharged by output_arrangement.backfill() from create_app(): the output's rows in today's
#: order are output_feed's catalog, ORM code a step cannot call (dev/changelog/1797).
_BF_OUTPUT_ARRANGEMENT = 'm159.output_arrangement'
_BF_OUTPUT_LOGIN_WATCHED = 'm165.output_login_watched'
_BF_OUTPUT_SORTS = 'm166.output_sorts'
_BF_LOGIN_HOME_ACCOUNT = 'm175.login_home_account'
#: Discharged by provider_channels.backfill() from create_app(): a provider channel is
#: written by the fold's recompute, which is ORM code and reads config (dev/changelog/2029).
_BF_PROVIDER_CHANNELS = 'm176.provider_channels'
#: Discharged by channel_groups.backfill_member_channels() from create_app(), after
#: _BF_PROVIDER_CHANNELS: a member's provider channel exists only once the fold's recompute
#: has written it, and members that turn out to be one stream are folded with a group event
#: each, which is ORM code (dev/changelog/2032).
_BF_GROUP_MEMBER_CHANNELS = 'm177.group_member_channels'
#: Discharged by recording_copies.backfill_targets() from create_app(), after
#: _BF_PROVIDER_CHANNELS: a row's provider channel exists only once the fold's recompute has
#: written it (dev/changelog/2033).
_BF_RECORDING_TARGETS = 'm178.recording_targets'
#: The members as migration 177 found them, kept until that backfill has read them.
GROUP_MEMBERS_BEFORE_177 = 'channel_group_members_m177'
#: Discharged by output_feed.backfill_provider_channels() from create_app(), after
#: _BF_PROVIDER_CHANNELS: everything the IPTV output stores about a plain channel is re-keyed
#: from an account's row to its provider channel, which exists only once the fold's recompute
#: has written it (dev/changelog/2036).
_BF_OUTPUT_PROVIDER_CHANNELS = 'm179.output_provider_channels'
#: The dynamic categories' members as migration 179 found them, kept until that backfill
#: has read them.
OUTPUT_DYNAMIC_MEMBERS_BEFORE_179 = 'output_dynamic_members_m179'
#: Discharged by epg_sources.backfill_provider_guides() from create_app(), after
#: _BF_PROVIDER_CHANNELS: a listing, a guide key, a first source and a group's listings pin
#: are re-keyed from an account's row to its provider channel, which exists only once the
#: fold's recompute has written it, and the copies of one stream's guide are folded by the
#: resolver, which is ORM code (dev/changelog/2039).
_BF_PROVIDER_GUIDES = 'm180.provider_guides'
#: Discharged by channel_answers.backfill() from create_app(), after _BF_PROVIDER_CHANNELS:
#: a provider channel takes the answers its carrier rows hold and its stream's score, which
#: need the provider channels the fold's recompute writes and the score replay, both ORM
#: code (dev/changelog/2042).
_BF_CHANNEL_ANSWERS = 'm181.channel_answers'
#: Discharged by channel_answers.backfill() from create_app(), with the obligation above: a
#: provider channel takes "its own guide row" and its place in the guide from its carrier
#: rows, every row of it then holds a copy, and the hide pass and the fold's ranking are
#: re-run for those rows, all ORM code (dev/changelog/2043).
_BF_GUIDE_ROWS = 'm182.guide_rows'
#: Discharged by sports_match.backfill_provider_channels() from create_app(), after
#: _BF_PROVIDER_CHANNELS: a sports match and the listing a recording was made from are re-keyed
#: from an account's row to its provider channel, which exists only once the fold's recompute
#: has written it, and the matches of one stream's copies are folded into one (dev/changelog/2044).
_BF_SPORTS_MATCH_CHANNELS = 'm183.sports_match_channels'
#: Which accounts are really curated lists: found once, at the upgrade, by
#: app/lineup_conversion.py::find_at_upgrade(), which registers a conversion for each.
_BF_LIST_ACCOUNTS = 'm187.list_accounts'
#: Discharged by event_channels.backfill_outside_game() from create_app(): which tests already
#: on record were of an event or team channel outside its game's time is asked of models that do
#: not exist here. 194's is the first form of the rule (dev/changelog/2203), 211's the one in
#: force (dev/changelog/2372); one pass answers both.
_BF_BEFORE_GAME_TESTS = 'm194.before_game_tests'
_BF_OUTSIDE_GAME_TESTS = 'm211.outside_game_tests'
#: Discharged by event_channels.keep_on_at_upgrade() from create_app(): the answer lives in
#: config.yaml, which a migration does not write (dev/changelog/2372).
_BF_EVENT_CHANNELS_ON = 'm212.event_channels_on'
#: The matches as migration 183 found them, keyed on a channel row, kept until that backfill
#: has read them.
SPORTS_MATCHES_BEFORE_183 = 'sports_matches_m183'
#: The guide tables as migration 180 found them, keyed on a channel row, kept until that
#: backfill has read them. {current table name: kept name}.
GUIDE_TABLES_BEFORE_180 = {
    'epg_entries': 'epg_entries_m180',
    'epg_alternate_entries': 'epg_alternate_entries_m180',
    'epg_channel_keys': 'epg_channel_keys_m180',
    'epg_channel_stretches': 'epg_channel_stretches_m180',
}


def _register_backfill(conn, cur, name: str):
    """Record that `name` still owes a backfill, and commit it.

    Call this immediately before the ALTER whose data it populates, never after: committing
    the obligation first is what guarantees no crash can leave the column present with its
    obligation lost, which is the whole defect being closed here.
    """
    cur.execute(_BACKFILL_LEDGER_DDL)
    cur.execute('INSERT OR IGNORE INTO migration_backfills (name, registered_at) VALUES (?, ?)',
                (name, _utc_stamp()))
    conn.commit()


def _backfill_pending(cur, name: str) -> bool:
    cur.execute(_BACKFILL_LEDGER_DDL)
    row = cur.execute('SELECT completed_at FROM migration_backfills WHERE name = ?',
                      (name,)).fetchone()
    return row is not None and row[0] is None


def _backfill_needed(cur, name: str, registered_now: bool) -> bool:
    """Whether `name`'s backfill still has to run. Names an interrupted earlier attempt in the
    log when it is resuming one rather than running it for the first time - an upgrade that
    died partway through is exactly the thing that must not pass silently."""
    if not _backfill_pending(cur, name):
        return False
    if not registered_now:
        log.warning('Backfill %s was registered by an earlier migration attempt that did not '
                    'finish - running it again now.', name)
    return True


def _finish_backfill(conn, cur, name: str):
    cur.execute('UPDATE migration_backfills SET completed_at = ? WHERE name = ?',
                (_utc_stamp(), name))
    conn.commit()


def _has_column(cur, table: str, column: str) -> bool:
    return any(r[1] == column for r in cur.execute(f'PRAGMA table_info({table})').fetchall())


def _step_ledger_name(version: int) -> str:
    return f'step.{version}'


def _note_step_started(conn, cur, version: int):
    """Record, before a step runs, that the runner is attempting it - and say so out loud
    when the record is already there from an attempt that never stamped.

    Without this the runner wrote nothing before a step, so after a crash between a step's
    own commit and the version stamp the retry logged the ordinary "Applying schema
    migration N" line and every guarded ALTER skipped quietly; only a step that owned a
    backfill ledger entry could say it was resuming. Same ledger, same rule as the
    backfills (dev/changelog/686): "already done" is a fact the runner recorded, and a
    resumed attempt is named rather than inferred from a column already being there."""
    name = _step_ledger_name(version)
    if _backfill_pending(cur, name):
        log.warning('Schema migration %d was started by an earlier attempt that did not '
                    'finish - running it again now; its guarded statements skip whatever '
                    'that attempt already applied', version)
    _register_backfill(conn, cur, name)


def obligation_pending(name: str) -> bool:
    """Whether `name`'s ledger entry is registered and not yet finished, asked through the
    ORM's own connection rather than a raw migration cursor.

    For an obligation a migration step registers but cannot discharge itself, because the
    work is ORM code that only exists once create_app() has built the models - see
    _BF_DUPLICATE_CAPTURE_CORRECTIONS. The gating rule is the same one the private helpers
    above enforce: the obligation is a recorded fact, never inferred from whether the work
    looks done.
    """
    from sqlalchemy import text
    # Asked of sqlite_master rather than by running the CREATE TABLE IF NOT EXISTS the private
    # helpers use: this runs on every startup for the life of the obligation, and a read has
    # no business taking a write lock to answer a question about a table a fresh database
    # legitimately does not have yet.
    present = db.session.execute(text(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='migration_backfills'"
    )).fetchone()
    if present is None:
        return False
    row = db.session.execute(
        text('SELECT completed_at FROM migration_backfills WHERE name = :n'),
        {'n': name}).fetchone()
    return row is not None and row[0] is None


def register_obligation(name: str):
    """Record that `name` is owed, through the ORM's connection, for phased work that is not
    a migration step's (an account's delete, which commits its channels a chunk at a time,
    dev/changelog/2148). A name already there is opened again. Executes; does NOT commit:
    the caller commits it before the work's first write, so the only state a stop can leave
    is an obligation with work still to do."""
    from sqlalchemy import text
    db.session.execute(text(_BACKFILL_LEDGER_DDL))
    db.session.execute(
        text('INSERT INTO migration_backfills (name, registered_at) VALUES (:n, :t) '
             'ON CONFLICT(name) DO UPDATE SET completed_at = NULL'),
        {'n': name, 't': _utc_stamp()})


def pending_obligations(prefix: str) -> list:
    """The names starting with `prefix` that are registered and not finished, in name
    order. Nothing for a database that has no ledger yet."""
    from sqlalchemy import text
    present = db.session.execute(text(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='migration_backfills'"
    )).fetchone()
    if present is None:
        return []
    return [n for (n,) in db.session.execute(
        text('SELECT name FROM migration_backfills WHERE completed_at IS NULL '
             'AND name LIKE :p ORDER BY name'), {'p': prefix.replace('%', '') + '%'})]


def finish_obligation(name: str):
    """Mark `name` discharged. Executes; does NOT commit - the caller owns the commit so the
    work and its completion stamp land as one retry_on_locked unit."""
    from sqlalchemy import text
    db.session.execute(
        text('UPDATE migration_backfills SET completed_at = :t WHERE name = :n'),
        {'t': _utc_stamp(), 'n': name})


def _utc_stamp() -> str:
    """Naive-UTC timestamp as a string. Written rather than handed to sqlite3's datetime
    adapter (deprecated in Python 3.12) because nothing reads these back as datetimes -
    the ledger is only ever asked whether completed_at is NULL."""
    return datetime.utcnow().isoformat(sep=' ', timespec='seconds')


# ---------------------------------------------------------------------------
# Migration steps - append only, never edit a shipped step (one narrow exception,
# see the module docstring)
# ---------------------------------------------------------------------------

def _m001_baseline(conn, cur):
    """Baseline: every additive migration + backfill from the pre-versioning era
    (formerly _migrate_db() in app/__init__.py). Fully idempotent, so it is safe on any
    pre-versioning DB vintage - on a fully up-to-date DB it is a near-no-op."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(accounts)').fetchall()]
    migrations = [
        ('account_type', "VARCHAR(32) NOT NULL DEFAULT 'm3u'"),
        ('m3u_url',      'VARCHAR(2048)'),
        ('epg_url',      'VARCHAR(2048)'),
    ]
    for col, definition in migrations:
        if col not in existing:
            cur.execute(f'ALTER TABLE accounts ADD COLUMN {col} {definition}')

    epg_existing = [r[1] for r in cur.execute('PRAGMA table_info(epg_entries)').fetchall()]
    if 'sub_title' not in epg_existing and epg_existing:
        cur.execute('ALTER TABLE epg_entries ADD COLUMN sub_title VARCHAR(512)')

    ch_existing = [r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()]
    ch_raw_url_added = bool(ch_existing) and 'raw_stream_url' not in ch_existing
    ch_dup_flag_added = bool(ch_existing) and 'is_duplicate_stream_url' not in ch_existing
    health_score_added = bool(ch_existing) and 'health_score' not in ch_existing
    # Registered before their ALTERs, per the ledger's own rule. A pre-versioning DB that the
    # old _migrate_db() already brought up to date registers nothing here, which is what keeps
    # its already-computed scores and flags from being recomputed on the way to version 1.
    if ch_raw_url_added:
        _register_backfill(conn, cur, _BF_URL_NORMALIZATION)
    if ch_dup_flag_added:
        _register_backfill(conn, cur, _BF_DUPLICATE_FLAGS)
    if health_score_added:
        _register_backfill(conn, cur, _BF_HEALTH_SCORES)

    if ch_existing and 'test_enabled' not in ch_existing:
        cur.execute('ALTER TABLE channels ADD COLUMN test_enabled BOOLEAN NOT NULL DEFAULT 1')
    if ch_raw_url_added:
        cur.execute('ALTER TABLE channels ADD COLUMN raw_stream_url VARCHAR(2048)')
        cur.execute('UPDATE channels SET raw_stream_url = stream_url WHERE raw_stream_url IS NULL')
    if ch_existing and 'notes' not in ch_existing:
        cur.execute('ALTER TABLE channels ADD COLUMN notes TEXT')
    if ch_dup_flag_added:
        cur.execute('ALTER TABLE channels ADD COLUMN is_duplicate_stream_url BOOLEAN NOT NULL DEFAULT 0')
    if health_score_added:
        cur.execute('ALTER TABLE channels ADD COLUMN health_score REAL')
        cur.execute('ALTER TABLE channels ADD COLUMN health_score_sample_count INTEGER NOT NULL DEFAULT 0')
        cur.execute('ALTER TABLE channels ADD COLUMN health_score_updated_at DATETIME')
        cur.execute('ALTER TABLE channels ADD COLUMN manual_health_adjustment INTEGER NOT NULL DEFAULT 0')
        cur.execute('ALTER TABLE channels ADD COLUMN manual_health_note TEXT')
    if ch_existing and 'default_profile_id' not in ch_existing:
        cur.execute('ALTER TABLE channels ADD COLUMN default_profile_id INTEGER REFERENCES recording_profiles(id)')

    ct_existing = [r[1] for r in cur.execute('PRAGMA table_info(channel_tests)').fetchall()]
    if ct_existing:
        ct_migrations = [
            ('duration_seconds',   'REAL'),
            ('connect_attempts',   'INTEGER DEFAULT 1'),
            ('audio_codec',        'VARCHAR(64)'),
            ('audio_channels',     'INTEGER'),
            ('audio_sample_rate',  'INTEGER'),
            ('audio_bitrate_kbps', 'REAL'),
            ('audio_language',     'VARCHAR(32)'),
            ('job_id',             'INTEGER REFERENCES on_demand_test_jobs(id)'),
            ('frame_count',        'INTEGER'),
            ('frame_pct',          'REAL'),
            ('screenshot_pruned',  'BOOLEAN NOT NULL DEFAULT 0'),
            ('quality_score',      'INTEGER'),
            ('lifetime_score_after', 'INTEGER'),
            ('quality_breakdown',  'TEXT'),
            ('blend_breakdown',    'TEXT'),
        ]
        for col, definition in ct_migrations:
            if col not in ct_existing:
                cur.execute(f'ALTER TABLE channel_tests ADD COLUMN {col} {definition}')

    rec_existing = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if rec_existing:
        rec_migrations = [
            ('channel_id',                'INTEGER'),
            ('channel_health_snapshot',   'TEXT'),
            ('recorded_resolution',       'VARCHAR(32)'),
            ('recorded_fps',              'REAL'),
            ('recorded_frame_count',      'INTEGER'),
            ('recorded_duration_seconds', 'REAL'),
            ('recorded_frame_pct',        'REAL'),
            ('recorded_bitrate_kbps',     'REAL'),
            ('recorded_audio_codec',      'VARCHAR(64)'),
            ('recorded_audio_channels',   'INTEGER'),
            ('health_gathered_at',        'DATETIME'),
            ('scheduled_start_time',      'DATETIME'),
            ('scheduled_stop_time',       'DATETIME'),
            ('program_start_time',        'DATETIME'),
            ('program_stop_time',         'DATETIME'),
            ('health_quality_score',      'INTEGER'),
            ('health_quality_breakdown',  'TEXT'),
            ('health_blend_breakdown',    'TEXT'),
            ('failure_reason',            'VARCHAR(64)'),
            ('profile_id',                'INTEGER REFERENCES recording_profiles(id)'),
        ]
        for col, definition in rec_migrations:
            if col not in rec_existing:
                cur.execute(f'ALTER TABLE recordings ADD COLUMN {col} {definition}')

    rp_existing = [r[1] for r in cur.execute('PRAGMA table_info(recording_profiles)').fetchall()]
    if rp_existing and 'pre_padding_minutes' not in rp_existing:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN pre_padding_minutes INTEGER NOT NULL DEFAULT 0')
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN post_padding_minutes INTEGER NOT NULL DEFAULT 0')
        if 'pre_padding_seconds' in rp_existing:
            # Padding was originally stored in seconds; convert existing values to minutes.
            cur.execute(
                'UPDATE recording_profiles SET '
                'pre_padding_minutes = CAST(ROUND(pre_padding_seconds / 60.0) AS INTEGER), '
                'post_padding_minutes = CAST(ROUND(post_padding_seconds / 60.0) AS INTEGER)'
            )
        rp_existing.append('pre_padding_minutes')
    if rp_existing and 'pre_padding_seconds' in rp_existing:
        # Old seconds columns are NOT NULL with no DB-level default and the model no
        # longer populates them, so leaving them in place breaks every future insert -
        # see dev/docs/BUGS.md 2026-07-15 "profile insert fails after padding unit change".
        cur.execute('ALTER TABLE recording_profiles DROP COLUMN pre_padding_seconds')
        cur.execute('ALTER TABLE recording_profiles DROP COLUMN post_padding_seconds')

    odj_existing = [r[1] for r in cur.execute('PRAGMA table_info(on_demand_test_jobs)').fetchall()]
    if odj_existing and 'disabled_channel_ids_json' not in odj_existing:
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN disabled_channel_ids_json TEXT')
    if odj_existing and 'recurring' not in odj_existing:
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN recurring BOOLEAN NOT NULL DEFAULT 0')
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN recur_day INTEGER')
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN recur_hour INTEGER')
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN recur_minute INTEGER')
    if odj_existing and 'recur_paused' not in odj_existing:
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN recur_paused BOOLEAN NOT NULL DEFAULT 0')
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN status_before_schedule VARCHAR(32)')
    if odj_existing and 'profile_id' not in odj_existing:
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN profile_id INTEGER REFERENCES health_check_profiles(id)')

    if rec_existing and 'total_bytes_recorded' in rec_existing:
        # Dead column - never read or written anywhere (dropped 2026-07-16).
        cur.execute('ALTER TABLE recordings DROP COLUMN total_bytes_recorded')

    # RECORDING_COMPLETE was renamed CAPTURE_COMPLETE 2026-07-16 (it fires at concat
    # start, not when the recording is fully done). Idempotent - matches 0 rows after
    # the first run.
    cur.execute(
        "UPDATE recording_events SET event_type = 'CAPTURE_COMPLETE' "
        "WHERE event_type = 'RECORDING_COMPLETE'"
    )

    # The ORM backfills below open their own connection (db.session), which would hit
    # "database is locked" against this connection's still-open write transaction -
    # commit the raw-SQL half first. Each one is then gated on its ledger obligation rather
    # than on the *_added flags, so a run interrupted after this commit finishes the job on
    # the next startup instead of skipping it forever.
    conn.commit()
    if _backfill_needed(cur, _BF_URL_NORMALIZATION, ch_raw_url_added):
        _backfill_url_normalization()
        _finish_backfill(conn, cur, _BF_URL_NORMALIZATION)
    if _backfill_needed(cur, _BF_DUPLICATE_FLAGS, ch_dup_flag_added):
        _backfill_duplicate_flags()
        _finish_backfill(conn, cur, _BF_DUPLICATE_FLAGS)
    if _backfill_needed(cur, _BF_HEALTH_SCORES, health_score_added):
        _backfill_health_scores()
        _finish_backfill(conn, cur, _BF_HEALTH_SCORES)


def _m002_program_title(conn, cur):
    """Add program_title/program_sub_title snapshot columns to recordings, then best-effort
    backfill from EPG entries still matching (channel_id, program_start_time). Older
    recordings whose entries were pruned (sync.epg_keep_days) simply stay NULL - the
    "find another airing" UI falls back to the recording name for those.

    Both subqueries order by e.id so a channel with duplicate entries at the same start_time
    (epg_entries has no uniqueness on (channel_id, start_time)) resolves title and sub_title
    from the same row - without it, SQL gives no guarantee the two LIMIT 1 subqueries agree,
    and a divergent index choice between them can silently attribute the two columns to two
    different EPG entries."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    for col in ('program_title', 'program_sub_title'):
        if col not in existing:
            cur.execute(f'ALTER TABLE recordings ADD COLUMN {col} VARCHAR(512)')
    cur.execute(
        'UPDATE recordings SET '
        'program_title = (SELECT e.title FROM epg_entries e '
        '  WHERE e.channel_id = recordings.channel_id '
        '    AND e.start_time = recordings.program_start_time ORDER BY e.id LIMIT 1), '
        'program_sub_title = (SELECT e.sub_title FROM epg_entries e '
        '  WHERE e.channel_id = recordings.channel_id '
        '    AND e.start_time = recordings.program_start_time ORDER BY e.id LIMIT 1) '
        'WHERE program_title IS NULL '
        '  AND program_start_time IS NOT NULL AND channel_id IS NOT NULL'
    )


def _m003_channel_group_columns(conn, cur):
    """Manual channel grouping: group_id FK columns on channels and recordings.
    The channel_groups table itself is created by db.create_all() (new table)."""
    for table in ('channels', 'recordings'):
        existing = [r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()]
        if 'group_id' not in existing:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN group_id INTEGER')


def _m004_unify_guide_health_checks(conn, cur):
    """Guide Channels becomes a pinned system OnDemandTestJob row ('TV Guide Channels'):
    is_system column, the system row itself (schedule copied from the legacy
    channel_testing.enabled/schedule_hour/test_days config keys, which _ensure_system_health_job
    in app/__init__.py removes from config.yaml after this runs), historical guide tests
    (job_id NULL) backfilled onto it, and the legacy channel_testing_daily APScheduler job
    dropped from the jobstore (its function no longer exists)."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(on_demand_test_jobs)').fetchall()]
    if 'is_system' not in existing:
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN is_system BOOLEAN NOT NULL DEFAULT 0')
        existing.append('is_system')

    row = cur.execute('SELECT id FROM on_demand_test_jobs WHERE is_system = 1').fetchone()
    if row is None:
        # load_config() still surfaces the legacy keys here even though they're gone from
        # _DEFAULTS - deep-merge keeps unknown file keys, and config-key removal happens
        # after migrations (see _ensure_system_health_job ordering note).
        from .config import load_config
        ct_cfg = load_config().get('channel_testing', {})
        # Both table vintages reach this INSERT, so the column list is filtered against what
        # the table actually has rather than frozen (see the module docstring): a DB old
        # enough to predate on_demand_test_jobs has it built by CURRENT create_all(), where
        # channel_ids_json is long gone (_m011) and recur_use_window is NOT NULL with no SQL
        # DEFAULT (_m029). On the era shape this produces the original statement unchanged.
        cols = [
            ('name',              'TV Guide Channels'),
            ('is_system',         1),
            ('status',            'SCHEDULED'),
            ('created_at',        datetime.utcnow()),
            ('recurring',         1),
            ('recur_day',         ct_cfg.get('test_days', 0)),
            ('recur_hour',        ct_cfg.get('schedule_hour', 2)),
            ('recur_minute',      0),
            ('recur_paused',      0 if ct_cfg.get('enabled', True) else 1),
            ('recur_use_window',  0),
            ('channel_ids_json',  '[]'),
        ]
        cols = [(name, value) for name, value in cols if name in existing]
        cur.execute(
            'INSERT INTO on_demand_test_jobs ({}) VALUES ({})'.format(
                ', '.join(name for name, _ in cols),
                ', '.join('?' for _ in cols),
            ),
            [value for _, value in cols],
        )
        system_id = cur.lastrowid
    else:
        system_id = row[0]

    cur.execute('UPDATE channel_tests SET job_id = ? WHERE job_id IS NULL', (system_id,))

    aps = cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='apscheduler_jobs'"
    ).fetchone()
    if aps:
        cur.execute("DELETE FROM apscheduler_jobs WHERE id = 'channel_testing_daily'")


def _m005_channel_group_health(conn, cur):
    """Group-as-a-whole lifetime health score on channel_groups (mirrors the Channel
    health columns) - see app/health_score.py::apply_recording_health_observation."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(channel_groups)').fetchall()]
    if 'health_score' not in existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN health_score FLOAT')
    if 'health_score_sample_count' not in existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN health_score_sample_count '
                    'INTEGER NOT NULL DEFAULT 0')
    if 'health_score_updated_at' not in existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN health_score_updated_at DATETIME')


def _m006_group_format_and_disable(conn, cur):
    """Channel-group format lock + member disable state (dev/changelog/159, 160):
    - channel_groups.format_resolution / format_fps: locked reference format (both NULL =
      auto-derived from best member; both set = pinned).
    - channel_groups.auto_disable_mismatched (default 1): the reconcile engine auto-disables
      format-mismatched members when on.
    - channels.group_disabled_reason: NULL=active, 'manual'=user-disabled, 'auto_mismatch'=
      engine-disabled for a format mismatch.
    No backfill - existing groups start auto-derived with auto-disable on, and the Part D
    startup sweep does the first reconcile (auto-disabling any pre-existing mismatches)."""
    cg_existing = [r[1] for r in cur.execute('PRAGMA table_info(channel_groups)').fetchall()]
    if 'format_resolution' not in cg_existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN format_resolution VARCHAR(32)')
    if 'format_fps' not in cg_existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN format_fps INTEGER')
    if 'auto_disable_mismatched' not in cg_existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN auto_disable_mismatched '
                    'BOOLEAN NOT NULL DEFAULT 1')

    ch_existing = [r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()]
    if 'group_disabled_reason' not in ch_existing:
        cur.execute('ALTER TABLE channels ADD COLUMN group_disabled_reason VARCHAR(32)')


def _m007_profile_retention(conn, cur):
    """recording_profiles.retention_days (nullable): per-profile override of the global
    recording.retention_days auto-delete window. NULL = use global; 0 = never delete."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(recording_profiles)').fetchall()]
    if 'retention_days' not in existing:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN retention_days INTEGER')


def _m008_segment_probe_columns(conn, cur):
    """recording_segments: capture-time stream-format columns (DESIGN.md section 5 -
    tech info must describe the original capture; probed by the watchdog once a
    segment has data). Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(recording_segments)').fetchall()}
    for name, ddl in [
        ('probe_resolution',     'VARCHAR(32)'),
        ('probe_fps',            'FLOAT'),
        ('probe_audio_codec',    'VARCHAR(64)'),
        ('probe_audio_channels', 'INTEGER'),
        ('probed_at',            'DATETIME'),
    ]:
        if name not in existing:
            cur.execute(f'ALTER TABLE recording_segments ADD COLUMN {name} {ddl}')


def _m009_group_kind_columns(conn, cur):
    """Groups unification 1/4 (DESIGN-groups-unification.md), additive half only:
    channel_groups.kind ('channel' | 'check_only', constants in database.py) and
    is_system. Existing groups are all kind='channel'; is_system stays 0 until 3/4's
    migration creates the system check_only group. The channel_group_members join
    table itself is created by db.create_all() (new table). Deliberately NOT here:
    the membership backfill and the DROP of channels.group_id/group_disabled_reason -
    those ship in 2/4's step, in the same release as the read-site rewrite, so the
    legacy columns stay authoritative until the restart that ships converted code
    (sequencing decided 2026-07-20)."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(channel_groups)').fetchall()]
    if 'kind' not in existing:
        cur.execute("ALTER TABLE channel_groups ADD COLUMN kind VARCHAR(32) "
                    "NOT NULL DEFAULT 'channel'")
    if 'is_system' not in existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN is_system BOOLEAN '
                    'NOT NULL DEFAULT 0')


def _m010_membership_backfill_and_drop(conn, cur):
    """Groups unification 2/4 (DESIGN-groups-unification.md): copy the legacy
    single-FK membership into channel_group_members, then DROP the two legacy
    channels columns. Ships in the same release as the membership-based read-site
    rewrite - after this step the join table is the only membership store.
    channel_group_members already exists at this point (db.create_all() runs before
    the migration runner). Position = id order within each group (arbitrary but
    stable; kind='channel' groups rank by score and ignore it). All raw SQL on the
    step's conn - no ORM. DROP COLUMN rehearsed against the exact live DDL in the
    1/4 session (passes on SQLite 3.45.1, indexes intact)."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()]
    if 'group_id' in existing:
        reason_expr = ('group_disabled_reason' if 'group_disabled_reason' in existing
                       else 'NULL')
        cur.execute(f"""
            INSERT OR IGNORE INTO channel_group_members
                (group_id, channel_id, position, disabled_reason, created_at)
            SELECT group_id, id,
                   ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY id) - 1,
                   {reason_expr}, CURRENT_TIMESTAMP
            FROM channels WHERE group_id IS NOT NULL
        """)
        cur.execute('ALTER TABLE channels DROP COLUMN group_id')
    if 'group_disabled_reason' in existing:
        cur.execute('ALTER TABLE channels DROP COLUMN group_disabled_reason')


def _m011_jobs_attach_to_groups(conn, cur):
    """Groups unification 3/4 (DESIGN-groups-unification.md): health-check jobs attach
    to a group instead of carrying their own channel list. Creates the pinned
    'TV Guide Channels' system check_only group (is_system=1, membership computed at
    run/display time - NO stored membership rows) and points the system job at it;
    every non-system job gets its own kind='check_only' group (name = job name) with
    membership rows in channel_ids_json order (position = list index) and
    disabled_channel_ids_json entries as disabled_reason='manual'; then DROPs both
    JSON columns. All raw SQL on the step's conn - no ORM.

    The 'check_only' / 'manual' literals and the columns holding them are era values with
    no counterpart in the current models: the unified model deleted kind, disabled_reason
    and auto_disable_mismatched, and step 41 refuses any database old enough to reach this
    step (dev/docs/DESIGN-channel-groups-model.md 4). It is kept spelled as it shipped so
    the ladder still describes what was actually done to a database of that vintage."""
    import json as _json
    existing = [r[1] for r in cur.execute('PRAGMA table_info(on_demand_test_jobs)').fetchall()]
    if 'group_id' not in existing:
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN group_id INTEGER '
                    'REFERENCES channel_groups(id)')

    # Every NOT NULL channel_groups column is supplied explicitly - the model's
    # Python-side defaults don't exist as SQL DEFAULTs on columns from the original
    # create_all-era table (name, in_guide).
    _insert_group = ("INSERT INTO channel_groups (name, kind, is_system, in_guide, "
                     "guide_sort_order, auto_disable_mismatched, health_score_sample_count, "
                     "created_at, updated_at) "
                     "VALUES (?, 'check_only', ?, 0, 0, 1, 0, "
                     "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)")

    row = cur.execute('SELECT id FROM channel_groups WHERE is_system=1').fetchone()
    if row is None:
        cur.execute(_insert_group, ('TV Guide Channels', 1))
        system_gid = cur.lastrowid
    else:
        system_gid = row[0]
    cur.execute('UPDATE on_demand_test_jobs SET group_id=? '
                'WHERE is_system=1 AND group_id IS NULL', (system_gid,))

    if 'channel_ids_json' in existing:
        jobs = cur.execute(
            'SELECT id, name, channel_ids_json, disabled_channel_ids_json '
            'FROM on_demand_test_jobs WHERE is_system=0 AND group_id IS NULL'
        ).fetchall()
        valid_ids = {r[0] for r in cur.execute('SELECT id FROM channels').fetchall()}
        for job_id, name, ids_json, disabled_json in jobs:
            try:
                ids = _json.loads(ids_json or '[]')
                disabled = set(_json.loads(disabled_json or '[]'))
            except ValueError:
                ids, disabled = [], set()
            cur.execute(_insert_group, (name, 0))
            gid = cur.lastrowid
            for pos, cid in enumerate(ids):
                if cid not in valid_ids:
                    continue
                cur.execute(
                    'INSERT OR IGNORE INTO channel_group_members '
                    '(group_id, channel_id, position, disabled_reason, created_at) '
                    'VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)',
                    (gid, cid, pos, 'manual' if cid in disabled else None))
            cur.execute('UPDATE on_demand_test_jobs SET group_id=? WHERE id=?',
                        (gid, job_id))
        cur.execute('ALTER TABLE on_demand_test_jobs DROP COLUMN channel_ids_json')
    if 'disabled_channel_ids_json' in existing:
        cur.execute('ALTER TABLE on_demand_test_jobs DROP COLUMN disabled_channel_ids_json')


def _m012_prerecord_checks(conn, cur):
    """Pre-recording health checks (DESIGN-prerecord-checks.md §3): additive columns for
    channel_tests.pre_check_recording_id (which recording a pre-check ran for) and
    recording_profiles.pre_check_enabled (nullable tri-state override, None = inherit the
    global channel_testing.pre_check.enabled flag). Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(channel_tests)').fetchall()}
    if 'pre_check_recording_id' not in existing:
        cur.execute('ALTER TABLE channel_tests ADD COLUMN pre_check_recording_id INTEGER '
                    'REFERENCES recordings(id)')

    existing = {row[1] for row in cur.execute('PRAGMA table_info(recording_profiles)').fetchall()}
    if 'pre_check_enabled' not in existing:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN pre_check_enabled BOOLEAN')


def _m013_channel_lifecycle(conn, cur):
    """Channel lifecycle tracking (DESIGN-sync-resilience.md §5): first_seen_at (set once
    at row creation) / last_seen_at (updated on every sync whose feed includes the
    channel) - the raw data behind the derived "missing from provider" / "new" display
    states and the SYNC_FEED_SHRUNK / SYNC_CHANNELS_MISSING / SYNC_CHANNELS_NEW alerts.
    Backfilled from COALESCE(created_at, now) so existing rows get a sane starting value.
    Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if 'first_seen_at' not in existing:
        cur.execute('ALTER TABLE channels ADD COLUMN first_seen_at DATETIME')
    if 'last_seen_at' not in existing:
        cur.execute('ALTER TABLE channels ADD COLUMN last_seen_at DATETIME')

    cur.execute(
        "UPDATE channels SET first_seen_at = COALESCE(first_seen_at, created_at, CURRENT_TIMESTAMP) "
        "WHERE first_seen_at IS NULL"
    )
    cur.execute(
        "UPDATE channels SET last_seen_at = COALESCE(last_seen_at, created_at, CURRENT_TIMESTAMP) "
        "WHERE last_seen_at IS NULL"
    )
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_last_seen_at ON channels (last_seen_at)')


def _m014_url_normalization_mode(conn, cur):
    """accounts.url_normalization: Boolean -> String mode (changelog/258 Spec §1).

    The old boolean's "enabled" had exactly one behavior - the MPEG-TS-without-live form -
    so True maps to 'mpegts' and an existing install keeps the URLs it already has. NULL
    stays NULL, meaning "use the global default".

    SQLite stores booleans as 1/0, and its dynamic typing lets the same column hold the new
    strings without a table rebuild, so this is an UPDATE rather than an ALTER. Written to
    be idempotent: rows already holding a mode string are left alone."""
    modes = ('disabled', 'mpegts', 'mpegts_live', 'hls')
    placeholders = ','.join('?' for _ in modes)
    cur.execute(
        f"UPDATE accounts SET url_normalization = 'mpegts' "
        f"WHERE url_normalization IN ('1', 1) "
        f"AND url_normalization NOT IN ({placeholders})", modes)
    cur.execute(
        f"UPDATE accounts SET url_normalization = 'disabled' "
        f"WHERE url_normalization IN ('0', 0) "
        f"AND url_normalization NOT IN ({placeholders})", modes)


def _m015_channel_test_quality_profile(conn, cur):
    """channel_tests: stream quality profile columns (DESIGN-stream-quality-profile.md §2).
    Informational-only capture of how a feed looks when it's up (codec/bit-depth/chroma/
    interlacing/coded-dims/CFR-VFR/bits-per-pixel-frame/timeline-gaps), separate from
    health_score. All nullable, populated on the next test - no backfill. Guarded ADD
    COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(channel_tests)').fetchall()}
    for name, ddl in [
        ('video_codec',          'VARCHAR(32)'),
        ('pix_fmt',              'VARCHAR(32)'),
        ('bit_depth',            'INTEGER'),
        ('chroma_subsampling',   'VARCHAR(8)'),
        ('interlaced',           'BOOLEAN'),
        ('coded_resolution',     'VARCHAR(32)'),
        ('is_vfr',               'BOOLEAN'),
        ('bits_per_pixel_frame', 'FLOAT'),
        ('timeline_gap_count',   'INTEGER'),
        ('timeline_gap_seconds', 'FLOAT'),
    ]:
        if name not in existing:
            cur.execute(f'ALTER TABLE channel_tests ADD COLUMN {name} {ddl}')


def _m016_conversion_progress(conn, cur):
    """recordings: supervised-conversion monitor state (dev/changelog/276).
    conversion_attempts + a persisted progress snapshot (pct/out_size/eta/started_at/
    updated_at) so a CONVERTING row can be monitored, auto-restarted, and rendered live on
    the detail strip and dashboard. All nullable, no backfill - populated on the next
    conversion. Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    for name, ddl in [
        ('conversion_attempts',     'INTEGER DEFAULT 0'),
        ('conversion_progress_pct', 'FLOAT'),
        ('conversion_out_size',     'INTEGER'),
        ('conversion_eta_seconds',  'INTEGER'),
        ('conversion_started_at',   'DATETIME'),
        ('conversion_updated_at',   'DATETIME'),
    ]:
        if name not in existing:
            cur.execute(f'ALTER TABLE recordings ADD COLUMN {name} {ddl}')


def _m017_epg_composite_index(conn, cur):
    """epg_entries: composite index on (channel_id, stop_time) for the per-account
    EPG-match correlated-EXISTS query (app/routes/accounts.py::_epg_match_counts;
    originally /channels/epg before that page's retirement, dev/changelog/631), which
    filters on both columns together and previously only had single-column indexes to
    scan the ~2M-row table. Measured 1.37s -> 0.34s on a scratch DB copy. A 3-column
    index adding start_time was tested and rejected (0.22s, marginal gain for a much
    larger index). Guarded CREATE INDEX IF NOT EXISTS, idempotent."""
    cur.execute(
        'CREATE INDEX IF NOT EXISTS ix_epg_entries_channel_stop '
        'ON epg_entries (channel_id, stop_time)'
    )


def _m018_account_sync_columns(conn, cur):
    """accounts: sync_interval_hours/sync_enabled/max_connections columns, folded in from
    the legacy app/scheduler.py::_migrate_db() (a different, pre-versioning ad-hoc migration
    than the one already folded into _m001_baseline above - that one lived in
    app/__init__.py). Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    for name, ddl in [
        ('sync_interval_hours', 'INTEGER'),
        ('sync_enabled',        'INTEGER NOT NULL DEFAULT 1'),
        ('max_connections',     'INTEGER'),
    ]:
        if name not in existing:
            cur.execute(f'ALTER TABLE accounts ADD COLUMN {name} {ddl}')


def _m019_account_constructed_url_count(conn, cur):
    """accounts: constructed_stream_url_count, cached count of channels whose stream URL
    was built by ChannelBin rather than supplied by the provider (backs the /accounts
    "Constructed URLs" badge). Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    if 'constructed_stream_url_count' not in existing:
        cur.execute('ALTER TABLE accounts ADD COLUMN constructed_stream_url_count INTEGER DEFAULT 0')


def _m020_recording_diagnostics_and_format(conn, cur):
    """recordings + recording_segments: seek-scan timeline stats and the stream format
    profile (dev/changelog/330). Five timeline_* columns on recordings hold what
    scan_video_timeline already measures and postprocessor.py discarded; the format columns
    hold what parse_ffprobe already returns and both recording-side callers discarded.
    Both tables get a profile because a re-encode changes codec and pixel format, so the
    output file's profile (recordings.recorded_*) is not necessarily the profile of what
    the provider sent (recording_segments.probe_*). All nullable, no backfill - populated
    on the next capture/post-process. Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    for name, ddl in [
        ('timeline_gap_count',           'INTEGER'),
        ('timeline_gap_seconds',         'FLOAT'),
        ('timeline_max_gap_seconds',     'FLOAT'),
        ('timeline_deficit_seconds',     'FLOAT'),
        ('timeline_damaged',             'BOOLEAN'),
        ('recorded_video_codec',         'VARCHAR(32)'),
        ('recorded_pix_fmt',             'VARCHAR(32)'),
        ('recorded_bit_depth',           'INTEGER'),
        ('recorded_chroma_subsampling',  'VARCHAR(8)'),
        ('recorded_interlaced',          'BOOLEAN'),
        ('recorded_coded_resolution',    'VARCHAR(32)'),
        ('recorded_is_vfr',              'BOOLEAN'),
        ('recorded_bits_per_pixel_frame', 'FLOAT'),
        ('recorded_audio_sample_rate',   'INTEGER'),
        ('recorded_audio_bitrate_kbps',  'FLOAT'),
        ('recorded_audio_language',      'VARCHAR(32)'),
    ]:
        if name not in existing:
            cur.execute(f'ALTER TABLE recordings ADD COLUMN {name} {ddl}')

    existing = {row[1] for row in cur.execute('PRAGMA table_info(recording_segments)').fetchall()}
    for name, ddl in [
        ('probe_video_codec',        'VARCHAR(32)'),
        ('probe_pix_fmt',            'VARCHAR(32)'),
        ('probe_bit_depth',          'INTEGER'),
        ('probe_chroma_subsampling', 'VARCHAR(8)'),
        ('probe_interlaced',         'BOOLEAN'),
        ('probe_coded_resolution',   'VARCHAR(32)'),
        ('probe_is_vfr',             'BOOLEAN'),
    ]:
        if name not in existing:
            cur.execute(f'ALTER TABLE recording_segments ADD COLUMN {name} {ddl}')


def _ensure_search_index_shape(conn, cur):
    """Bring the FTS index tables up to the shape app/search_index.py currently expects.

    Every migration below that rebuilds an index does so through the **current** shared SQL
    in search_index.py, not a copy pinned to its own era - that is what keeps one home for
    the rebuild. The cost of that choice is this function: a database migrating up from an
    older version reaches those steps with an older-shaped chan_prog, and the current rebuild
    would fail on a column it does not have. So each of them calls this first.

    Widening chan_prog is an ALTER; widening chan_prog_fts is not - an FTS5 virtual table's
    column set is fixed at creation, so it is dropped and recreated. Both are safe here
    because chan_prog is a derived cache with no source of truth in it: the rebuild that
    follows repopulates every row.
    """
    from .search_index import SEARCH_INDEX_DDL
    for stmt in SEARCH_INDEX_DDL:
        cur.execute(stmt)

    cols = [r[1] for r in cur.execute('PRAGMA table_info(chan_prog)').fetchall()]
    if 'description' not in cols:
        cur.execute('ALTER TABLE chan_prog ADD COLUMN description TEXT')

    fts_cols = [r[1] for r in cur.execute('PRAGMA table_info(chan_prog_fts)').fetchall()]
    if 'description' not in fts_cols:
        cur.execute('DROP TABLE chan_prog_fts')
        for stmt in SEARCH_INDEX_DDL:
            cur.execute(stmt)
    conn.commit()


def _m021_search_indexes(conn, cur):
    """FTS5 trigram search indexes: ch_fts over channels, chan_prog + chan_prog_fts over
    future EPG (dev/changelog/364). The DDL is shared with app/search_index.py rather than
    copied, because create_app() has to run the same statements on the fresh-database path -
    create_all() cannot build a virtual table and this runner skips every step on a fresh DB.

    The first build runs here so an existing database comes up already indexed instead of
    serving an empty index until its next sync. The raw half is committed before the ORM
    rebuild starts: db.session opens its own connection, which would deadlock against this
    step's open write transaction.
    """
    from .search_index import SEARCH_INDEX_NAMES, STATUS_OK, rebuild_through_cursor
    _ensure_search_index_shape(conn, cur)

    # Built on this cursor, not through rebuild_search_indexes(): that helper alerts on
    # failure, and alerts write Alert rows through the ORM while this transaction is open.
    # A failure here aborts startup with the snapshot intact, which is the louder outcome.
    for name in SEARCH_INDEX_NAMES:
        duration_ms, row_count, _watermark = rebuild_through_cursor(name, conn, cur)
        cur.execute(
            'INSERT INTO search_index_state (name, status, rebuilt_at, duration_ms, row_count) '
            'VALUES (?, ?, ?, ?, ?) '
            'ON CONFLICT(name) DO UPDATE SET status=excluded.status, '
            'rebuilt_at=excluded.rebuilt_at, duration_ms=excluded.duration_ms, '
            'row_count=excluded.row_count, error=NULL',
            (name, STATUS_OK, datetime.utcnow(), duration_ms, row_count),
        )
        conn.commit()
        log.info('Search index %r built in %d ms (%d rows)', name, duration_ms, row_count)


def _m022_search_index_watermark(conn, cur):
    """search_index_state.source_watermark + a rebuild that records it (dev/changelog/365).

    The column is what lets a readiness check detect an index whose rebuild never ran, which
    matters from this release on because the channel search actually reads the index now.

    The rebuild is not optional housekeeping. Backfilling the column from a watermark read
    *now* would assert that the existing index matches today's source, which is exactly the
    claim that cannot be verified after the fact - syncs have run since it was built. So the
    indexes are rebuilt here and the watermark recorded from that build, the same way m021
    did its first build, for the same reason: come up genuinely indexed rather than
    plausibly indexed.
    """
    from .search_index import SEARCH_INDEX_NAMES, STATUS_OK, rebuild_through_cursor
    existing = [r[1] for r in cur.execute('PRAGMA table_info(search_index_state)').fetchall()]
    if 'source_watermark' not in existing:
        cur.execute('ALTER TABLE search_index_state ADD COLUMN source_watermark TEXT')
    conn.commit()
    _ensure_search_index_shape(conn, cur)

    for name in SEARCH_INDEX_NAMES:
        duration_ms, row_count, watermark = rebuild_through_cursor(name, conn, cur)
        cur.execute(
            'INSERT INTO search_index_state '
            '(name, status, rebuilt_at, duration_ms, row_count, source_watermark) '
            'VALUES (?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(name) DO UPDATE SET status=excluded.status, '
            'rebuilt_at=excluded.rebuilt_at, duration_ms=excluded.duration_ms, '
            'row_count=excluded.row_count, source_watermark=excluded.source_watermark, '
            'error=NULL',
            (name, STATUS_OK, datetime.utcnow(), duration_ms, row_count, watermark),
        )
        conn.commit()
        log.info('Search index %r rebuilt in %d ms (%d rows, watermark %r)',
                 name, duration_ms, row_count, watermark)


def _m023_chan_prog_description(conn, cur):
    """chan_prog + chan_prog_fts widen to carry the program description.

    Descriptions are where this app's searches actually land - an EPG title is often just
    "Live Sport", with the teams named only in the description - so a channel search that
    cannot see them misses the results a user is actually looking for
    (dev/docs/DESIGN-search-indexes.md sections 3 and 4.1).

    This is a full rebuild of the programs index, not a backfill: description is part of the
    DISTINCT that produces chan_prog, so adding it changes which rows exist (+15% at
    production scale), not just what is in them. Expect roughly a minute on a database with a
    full EPG - ~27s for the DISTINCT scan, ~2s to repopulate, ~33s for the chunked FTS
    population. The channels index is untouched and deliberately not rebuilt.
    """
    from .search_index import (SEARCH_INDEX_PROGRAMS, STATUS_OK, rebuild_through_cursor)
    _ensure_search_index_shape(conn, cur)

    duration_ms, row_count, watermark = rebuild_through_cursor(SEARCH_INDEX_PROGRAMS, conn, cur)
    cur.execute(
        'INSERT INTO search_index_state '
        '(name, status, rebuilt_at, duration_ms, row_count, source_watermark) '
        'VALUES (?, ?, ?, ?, ?, ?) '
        'ON CONFLICT(name) DO UPDATE SET status=excluded.status, '
        'rebuilt_at=excluded.rebuilt_at, duration_ms=excluded.duration_ms, '
        'row_count=excluded.row_count, source_watermark=excluded.source_watermark, '
        'error=NULL',
        (SEARCH_INDEX_PROGRAMS, STATUS_OK, datetime.utcnow(), duration_ms, row_count,
         watermark),
    )
    conn.commit()
    log.info('Search index %r rebuilt with descriptions in %d ms (%d rows, watermark %r)',
             SEARCH_INDEX_PROGRAMS, duration_ms, row_count, watermark)


def _m024_channel_search_support(conn, cur):
    """channels: url_normalizable + the facet indexes the revamped channel search needs.

    Two independent pieces that ship together because both exist only to serve
    app/channel_search.py and neither is worth its own restart:

    **url_normalizable** backs the "Hide 'not normalized' URLs" standing option, which is on
    by default and therefore gates every query the search runs. It is
    accounts.url_is_normalizable(raw_stream_url) - a regex over the URL path - and there is
    no SQL spelling of it: deriving it per request meant fetching all 136,130 URLs and
    running the regex on each (~1.3s measured), the exact hidden-I/O shape CLAUDE.md
    forbids. Do NOT try to replace it with a LIKE/GLOB on stream_url; a bare numeric path is
    an Icecast radio mount, and URL-shape heuristics on this data have been measured wrong
    before (CLAUDE.md, the live-vs-VOD rule).

    ADD COLUMN with a constant default is metadata-only in SQLite, so the backfill only has
    to write the minority that is False (852 of 136,130 on this database).

    **The five indexes** are what dev/changelog/395's A5 measurement found actually moves the
    unfiltered facet pass, which is the default page load and costs ~295ms unindexed. The win
    is not a covering index (that was the hypothesis, and it was worth only 295 -> 238ms) but
    ordered single-column indexes, so each facet's GROUP BY / COUNT(*) FILTER is an index
    scan already in group order and needs no sort or hash: category 67ms -> 11.7ms, and the
    health + other pass 68ms -> 39.8ms. The account facet needs nothing - the
    (account_id, stream_id) unique constraint's autoindex already covers it.

    ix_channels_health carries manual_health_adjustment as a second column deliberately: the
    health band is the *effective* score (health_score + manual_health_adjustment, what
    _macros.html::health_score_badge shows), so an index on health_score alone would not
    cover the aggregate and SQLite would fall back to the table.
    """
    from .accounts import url_is_normalizable

    existing = {row[1] for row in cur.execute('PRAGMA table_info(channels)').fetchall()}
    added = 'url_normalizable' not in existing
    if added:
        _register_backfill(conn, cur, _BF_URL_NORMALIZABLE)
        cur.execute('ALTER TABLE channels ADD COLUMN url_normalizable '
                    'BOOLEAN NOT NULL DEFAULT 1')
        conn.commit()
    # Gated on the ledger, not on `added`: the writes below commit in chunks, so an
    # interrupted run leaves the column present and the flags partly written, and reading
    # the column's existence as "done" would freeze that half-written state permanently.
    # Re-running is safe - every flag is derived from the URL, not from a diff.
    if _backfill_needed(cur, _BF_URL_NORMALIZABLE, added):
        # raw_stream_url is what normalization actually reads; stream_url is the fallback
        # for rows synced before raw_stream_url existed, matching
        # routes/channels.py::_unnormalizable_channel_ids.
        rows = cur.execute('SELECT id, raw_stream_url, stream_url FROM channels').fetchall()
        bad = [r[0] for r in rows if not url_is_normalizable(r[1] or r[2] or '')]
        for lo in range(0, len(bad), 500):
            chunk = bad[lo:lo + 500]
            cur.execute('UPDATE channels SET url_normalizable = 0 WHERE id IN '
                        f'({",".join("?" * len(chunk))})', chunk)
            conn.commit()
        log.info('Backfill: %d of %d channels have no normalizable stream URL',
                 len(bad), len(rows))
        _finish_backfill(conn, cur, _BF_URL_NORMALIZABLE)

    for name, cols in [
        ('ix_channels_category_name',           'category_name'),
        ('ix_channels_in_guide',                'in_guide'),
        ('ix_channels_is_duplicate_stream_url', 'is_duplicate_stream_url'),
        ('ix_channels_test_enabled',            'test_enabled'),
        ('ix_channels_health',                  'health_score, manual_health_adjustment'),
    ]:
        cur.execute(f'CREATE INDEX IF NOT EXISTS {name} ON channels ({cols})')
    conn.commit()


def _m025_epg_start_stop_index(conn, cur):
    """epg_entries: composite (start_time, stop_time) for the airing grain's first page.

    The airing grain's default list is `WHERE stop_time > now ORDER BY start_time LIMIT n`,
    which is the query behind the very first paint of the Guide (EPG) tab. Without this index
    SQLite walks ix_epg_entries_start_time in start order and reads the TABLE row for each one
    to test stop_time, so it has to touch and discard every already-ended row before the first
    match - 746,003 of them on this database. With both columns in one index the same walk
    tests stop_time off the index and skips that prefix without a table read.

    Measured on the production database (1,418,920 EPG rows), warm, best of three:
    **1,716ms -> 127ms**, a 13.5x win. The index builds in 3.6s.

    TWO THINGS A FUTURE EDITOR SHOULD NOT RE-DERIVE, both measured 2026-07-31:

    * **stop_time was ALREADY indexed** and has been since the original schema
      (database.py's EPGEntry.stop_time carries index=True). A bare (stop_time) index was
      once proposed on the theory that it was missing, and the unfiltered list's 2-7s was
      blamed on that; the count cited as 1,242ms measures 42ms here. The index that really
      was missing is this composite. Do not add a bare (stop_time) index expecting a win -
      it exists.
    * **This does NOT make the unfiltered airing list fast**, and that is not a defect in this
      index. What is left is `_standing_breakdown`'s GROUP BY over the 1.4M-row
      epg_entries/channels join: ~900ms floor, plus 0.6-1.1s for each cluster-scoped standing
      option that is on. That is a caching question, not an indexing one - see
      DESIGN-channel-search.md 10's second deliberate lever - and it stays open.

    Full write-up: dev/changelog/414.
    """
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_entries_start_stop '
                'ON epg_entries (start_time, stop_time)')
    conn.commit()


def _m026_channel_failure_streak(conn, cur):
    """channels: consecutive_test_failures column (dev/changelog/478) - the trailing count
    of consecutive FAILED ChannelTest rows (CANCELLED skipped, mirroring
    score_test_quality's own CANCELLED exclusion), maintained going forward by
    health_score.py::apply_test_health_observation. A distinct signal from health_score:
    its decay-weighted blend can leave a channel with a good prior history well above
    the failing band through weeks of hard test failures (measured: channel 9083
    sat at effective score 46.7 after 17 straight days FAILED).

    Backfilled from existing ChannelTest history below so an already-streaking channel
    is flagged the moment this migration runs, not only after a fresh run of future
    failures re-earns it."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()]
    added = 'consecutive_test_failures' not in existing
    if added:
        _register_backfill(conn, cur, _BF_FAILURE_STREAK)
        cur.execute('ALTER TABLE channels ADD COLUMN consecutive_test_failures '
                    'INTEGER NOT NULL DEFAULT 0')
    # Same lock-avoidance rule as _m001_baseline: commit the raw-SQL half before the
    # ORM backfill below opens its own db.session connection. The backfill is gated on the
    # ledger rather than on `added`, so the gap between those two commits cannot swallow it.
    conn.commit()
    if _backfill_needed(cur, _BF_FAILURE_STREAK, added):
        _backfill_consecutive_test_failures()
        _finish_backfill(conn, cur, _BF_FAILURE_STREAK)


def _m027_sync_log_added_removed(conn, cur):
    """account_sync_logs: channels_added/channels_removed columns (dev/changelog/480) -
    per-sync added/removed breakdown for the account-activity view. NULL on rows synced
    before this migration - Product Principle 1: "not tracked", never a false zero. No
    backfill - a real historical value can't be reconstructed for old rows."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(account_sync_logs)').fetchall()]
    if 'channels_added' not in existing:
        cur.execute('ALTER TABLE account_sync_logs ADD COLUMN channels_added INTEGER')
    if 'channels_removed' not in existing:
        cur.execute('ALTER TABLE account_sync_logs ADD COLUMN channels_removed INTEGER')
    conn.commit()


def _m028_near_empty_and_capture_quality(conn, cur):
    """recordings/recording_segments: near-empty/slate segment detection rollup +
    capture-quality correction breakdown (dev/changelog/484). NULL on rows
    predating this migration - Product Principle 1: "not evaluated", never a false negative.
    No backfill - the underlying segment byte/span data still exists for old rows, but
    recomputing it retroactively is out of scope for an additive migration."""
    rec_cols = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'near_empty_segment_count' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN near_empty_segment_count INTEGER')
    if 'near_empty_seconds' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN near_empty_seconds FLOAT')
    if 'capture_quality_breakdown' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN capture_quality_breakdown TEXT')

    seg_cols = [r[1] for r in cur.execute('PRAGMA table_info(recording_segments)').fetchall()]
    if 'near_empty' not in seg_cols:
        cur.execute('ALTER TABLE recording_segments ADD COLUMN near_empty BOOLEAN')
    conn.commit()


def _m029_check_window_columns(conn, cur):
    """on_demand_test_jobs: maintenance-window dispatch columns (app/check_window.py).
    recur_use_window opts a recurring check into the dispatcher instead of an exact
    recur_hour:recur_minute CronTrigger; last_full_run_at is the due_jobs() ordering key
    (set only on an untruncated finish); window_skip_until is "skip next run" for a job
    with no APScheduler job to modify_job. No backfill - all default False/NULL, meaning
    every existing recurring check keeps running at its exact time until explicitly
    switched into the window."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(on_demand_test_jobs)').fetchall()]
    if 'recur_use_window' not in existing:
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN recur_use_window BOOLEAN NOT NULL DEFAULT 0')
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN last_full_run_at DATETIME')
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN window_skip_until DATETIME')
    conn.commit()


def _m030_group_clone_provenance(conn, cur):
    """channel_groups: cloned_from_group_id/cloned_from_name, a one-time provenance
    note stamped by clone_group() (app/routes/channel_groups.py) - "auto-select
    channels" on a health check, and the plain group Clone action, both go through
    it. Deliberately NOT a live pairing (see `paired`/attached_checks): the two
    groups are meant to diverge freely after the clone, same as the rest of that
    route's contract. No backfill - existing groups predate cloning-with-a-note and
    have no source to record."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(channel_groups)').fetchall()]
    if 'cloned_from_group_id' not in existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN cloned_from_group_id INTEGER')
        cur.execute('ALTER TABLE channel_groups ADD COLUMN cloned_from_name VARCHAR(255)')
    conn.commit()


def _m031_account_provider_info(conn, cur):
    """accounts: capture what the Xtream auth response's user_info/server_info blocks
    carry and previously discarded (dev/changelog/534) - subscription expiry, trial
    status, the provider's own connection entitlement, allowed output formats, and its
    declared stream origin. All nullable, always None for M3U accounts (no such response),
    populated going forward only - no backfill, since older syncs never captured this.
    Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    for name, ddl in [
        ('provider_status',                 'VARCHAR(32)'),
        ('provider_exp_date',               'DATETIME'),
        ('provider_is_trial',               'BOOLEAN'),
        ('provider_max_connections',        'INTEGER'),
        ('provider_active_connections',     'INTEGER'),
        ('provider_allowed_output_formats', 'VARCHAR(255)'),
        ('provider_stream_origin',          'VARCHAR(255)'),
    ]:
        if name not in existing:
            cur.execute(f'ALTER TABLE accounts ADD COLUMN {name} {ddl}')


def _m032_segment_channel_id(conn, cur):
    """recording_segments: channel_id, so a channel-group recording's segments say which
    member channel actually captured them - Recording.channel_id only ever holds whichever
    member is CURRENT, which changes under failover (dev/changelog/536-adjacent work).
    Guarded ADD COLUMN, idempotent.

    Backfill: a non-group recording's segments all get its one recordings.channel_id -
    trivial, no correlation needed. A group recording is reconstructed from its own
    GROUP_MEMBER_SELECTED/GROUP_FAILOVER RecordingEvents (extra_data.channel_id /
    .to_channel_id), each carrying the timestamp its channel became active; every segment
    gets whichever transition's timestamp was the latest one at-or-before its own started_at.
    A group recording with no such events (edge case - predates the events, or the initial
    selection failed) falls back to recordings.channel_id, same as a non-group recording.
    """
    import json as _json

    existing = {row[1] for row in cur.execute('PRAGMA table_info(recording_segments)').fetchall()}
    added = 'channel_id' not in existing
    if added:
        _register_backfill(conn, cur, _BF_SEGMENT_CHANNEL)
        cur.execute('ALTER TABLE recording_segments ADD COLUMN channel_id INTEGER REFERENCES channels(id)')
        conn.commit()
    # The correlation below commits in stages, so returning early on "the column is there"
    # would leave a partially-correlated run frozen that way for good. Every segment's
    # channel is recomputed from the recording and its own events, so a re-run is a repeat
    # of the same answer rather than an increment on it.
    if not _backfill_needed(cur, _BF_SEGMENT_CHANNEL, added):
        return

    cur.execute(
        'UPDATE recording_segments SET channel_id = ('
        '  SELECT r.channel_id FROM recordings r WHERE r.id = recording_segments.recording_id'
        ') WHERE recording_id IN (SELECT id FROM recordings WHERE group_id IS NULL)'
    )
    conn.commit()

    group_recordings = cur.execute(
        'SELECT id, channel_id FROM recordings WHERE group_id IS NOT NULL'
    ).fetchall()
    for rec_id, rec_channel_id in group_recordings:
        events = cur.execute(
            "SELECT timestamp, extra_data, event_type FROM recording_events "
            "WHERE recording_id = ? AND event_type IN ('GROUP_MEMBER_SELECTED', 'GROUP_FAILOVER') "
            "ORDER BY timestamp, id", (rec_id,)
        ).fetchall()
        transitions = []  # (timestamp, channel_id), ascending
        for ts, extra_json, event_type in events:
            try:
                extra = _json.loads(extra_json or '{}')
            except ValueError:
                continue
            key = 'channel_id' if event_type == 'GROUP_MEMBER_SELECTED' else 'to_channel_id'
            cid = extra.get(key)
            if cid is not None:
                transitions.append((ts, cid))

        segments = cur.execute(
            'SELECT id, started_at FROM recording_segments WHERE recording_id = ? '
            'ORDER BY segment_number', (rec_id,)
        ).fetchall()
        for seg_id, started_at in segments:
            channel_id = rec_channel_id
            for ts, cid in transitions:
                if started_at is not None and ts <= started_at:
                    channel_id = cid
                else:
                    break
            cur.execute('UPDATE recording_segments SET channel_id = ? WHERE id = ?',
                        (channel_id, seg_id))
    conn.commit()
    _finish_backfill(conn, cur, _BF_SEGMENT_CHANNEL)


def _m033_account_xtream_debug_override(conn, cur):
    """accounts: xtream_debug_override, letting one account use the Fetch & Dump / Sync
    from dump troubleshooting tools without flipping the global debug.xtream_debug_mode
    flag on for every account (dev/changelog/547). Guarded ADD COLUMN, idempotent. No
    backfill - defaults false, same as a fresh column."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    if 'xtream_debug_override' not in existing:
        cur.execute(
            'ALTER TABLE accounts ADD COLUMN xtream_debug_override BOOLEAN NOT NULL DEFAULT 0')


def _m034_channel_test_multi_track(conn, cur):
    """channel_tests: multi-track detection (dev/changelog/564). parse_ffprobe() now
    enumerates every stream instead of stopping at the first video/first audio match;
    video_codec/audio_codec etc still describe track 0 only, these three columns cover
    what's beyond that. video_track_count/audio_track_count are plain counts (sortable/
    filterable); extra_tracks is JSON - a per-track list can't be flattened into scalar
    columns, same shape as the existing quality_breakdown/blend_breakdown columns. All
    nullable, populated on the next test - no backfill. Guarded ADD COLUMN, idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(channel_tests)').fetchall()}
    for name, ddl in [
        ('video_track_count', 'INTEGER'),
        ('audio_track_count', 'INTEGER'),
        ('extra_tracks',      'TEXT'),
    ]:
        if name not in existing:
            cur.execute(f'ALTER TABLE channel_tests ADD COLUMN {name} {ddl}')


def _m035_dead_stream_retry(conn, cur):
    """recordings: dead-stream fast-fail retry budget (dead_stream_retry_count/next_retry_at)
    for the RETRYING status. Guarded ADD COLUMN, idempotent. No backfill - defaults to 0/NULL,
    same as a fresh column, and no pre-existing row could ever have been RETRYING."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if 'dead_stream_retry_count' not in existing:
        cur.execute(
            'ALTER TABLE recordings ADD COLUMN dead_stream_retry_count INTEGER NOT NULL DEFAULT 0')
    if 'next_retry_at' not in existing:
        cur.execute('ALTER TABLE recordings ADD COLUMN next_retry_at DATETIME')


def _m036_epg_duration_column(conn, cur):
    """epg_entries: duration_minutes, a VIRTUAL GENERATED column for the EPG Deep Search
    program-length filter (dev/changelog/594).

    Deliberately NOT a stored/app-maintained column. duration_minutes carries no information
    start_time/stop_time don't already have, so writing it from Python on every EPG upsert
    would be a second source of truth for one fact (the exact thing CLAUDE.md's Measurements
    rule warns against) with no benefit and a real drift risk. A VIRTUAL generated column is
    computed by SQLite itself from the two real columns, so it can never disagree with them,
    and the EPG sync path needs zero changes - it already writes only start_time/stop_time.

    Adding a VIRTUAL column to an existing table is schema-only (nothing is stored, so there
    is no table rewrite) - confirmed on a scratch copy of the production database (714,553
    rows): 0.05s. The index is what costs anything, and unlike a plain expression index, the
    query only has to spell a normal column name (`duration_minutes BETWEEN a AND b`) rather
    than repeat the generating expression verbatim for the planner to recognize it - one less
    place for a hand-copied expression to drift out of sync.

    Measured on that same scratch copy: an unindexed `duration_minutes BETWEEN 60 AND 240`
    scan is 11.26s; EXPLAIN QUERY PLAN confirms it is a full table scan. Indexed, the same
    query is 0.02s (562x) and the plan reads
    `SEARCH epg_entries USING INDEX ix_epg_entries_duration (duration_minutes>? AND
    duration_minutes<?)` - SQLite does use a b-tree index built on a generated column, which
    is not guaranteed by the SQL standard and is worth confirming empirically rather than
    assuming (dev/changelog/594's investigation for #16 in the same batch found two indexes
    that did NOT get picked up for a different query - this is not automatic). Index build
    took 1.25s at this row count.

    Guarded both ways (existing column, existing index via IF NOT EXISTS) so a re-run is a
    no-op, same as every other migration here.

    Uses `table_xinfo`, not the `table_info` every other migration's guard uses:
    **`PRAGMA table_info` never lists a generated column** (SQLite hides them there for
    compatibility with older readers - confirmed empirically, not documented behavior taken
    on faith). Guarding with `table_info` looks identical to every other additive migration
    and passes a first run clean, but the column is never seen as "already there," so a
    second run's ALTER TABLE hits `duplicate column name` instead of being the no-op every
    other migration in this file is. `table_xinfo` is the PRAGMA that includes generated/
    hidden columns.
    """
    existing = {row[1] for row in cur.execute('PRAGMA table_xinfo(epg_entries)').fetchall()}
    if 'duration_minutes' not in existing:
        cur.execute(
            'ALTER TABLE epg_entries ADD COLUMN duration_minutes INTEGER '
            'GENERATED ALWAYS AS '
            '(CAST((julianday(stop_time) - julianday(start_time)) * 1440 AS INTEGER)) VIRTUAL')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_entries_duration '
                'ON epg_entries (duration_minutes)')
    conn.commit()


def _m037_channel_logo_cache(conn, cur):
    """channels: logo_cache_path/logo_cache_source_url for local logo caching
    (app/logo_cache.py, dev/changelog/601). logo_cache_path is the cached file's name
    in the logos subfolder of recording.images_dir,
    NULL until the background job fetches it (or if the fetch failed/wasn't an image).
    logo_cache_source_url is the exact provider logo_url the cache was built from (or
    last attempted against) - comparing it to the current logo_url on each sync is the
    whole change-detection mechanism (refetch only when the URL string itself changes,
    no ETag/conditional-GET polling - deliberate, not a placeholder for something
    smarter). Both nullable, no backfill - a
    fresh column, same as a channel that has never been cached. Guarded ADD COLUMN,
    idempotent."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if 'logo_cache_path' not in existing:
        cur.execute('ALTER TABLE channels ADD COLUMN logo_cache_path VARCHAR(255)')
    if 'logo_cache_source_url' not in existing:
        cur.execute('ALTER TABLE channels ADD COLUMN logo_cache_source_url VARCHAR(2048)')


def _m038_channel_search_text_watermark(conn, cur):
    """channels: search_text_updated_at, the stamp the channels search index's staleness
    watermark now reads (app/search_index.py::_SOURCE_WATERMARK_SQL, dev/changelog/674).
    Guarded ADD COLUMN + index, idempotent.

    **No backfill, deliberately.** NULL reads as "nothing this index covers has changed since
    the column existed", which is a perfectly good watermark - it only ever has to match
    itself - so there is no data half that a retry could skip. That keeps this step out of the
    interrupted-backfill class where the column-exists check passes on the retry and the rows
    are left half-populated forever.

    The last statement re-records the channels index's stored watermark in the new format.
    Without it every existing install reads stale the instant it starts - the stored string
    ends in a last_seen_at and the computed one now ends in an empty stamp - and pays a full
    rebuild plus a degraded search window for a format change that moved no data. It is
    applied ONLY where the stored watermark still equals what the OLD expression computes
    right now, i.e. where the index really is fresh; if it does not match, that index was
    already stale before this migration and the row is left alone so it still reads stale
    afterwards.

    Both watermark expressions are spelled out literally rather than imported from
    search_index.py. A migration has to keep working against the schema of its own era, and
    that dict is exactly what _m038 rewrites.
    """
    existing = {row[1] for row in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if 'search_text_updated_at' not in existing:
        cur.execute('ALTER TABLE channels ADD COLUMN search_text_updated_at DATETIME')
    # Same name create_all() gives the model's index=True, so a fresh install and a migrated
    # one carry the identical index - the defect class _m024's five facet indexes fell into.
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_search_text_updated_at '
                'ON channels (search_text_updated_at)')

    if not cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                       "AND name='search_index_state'").fetchone():
        return

    def _mark(*statements):
        parts = [cur.execute(sql).fetchone()[0] for sql in statements]
        return '/'.join('' if p is None else str(p) for p in parts)

    old = _mark('SELECT MAX(id) FROM channels', 'SELECT MAX(last_seen_at) FROM channels')
    new = _mark('SELECT MAX(id) FROM channels',
                'SELECT MAX(search_text_updated_at) FROM channels')
    cur.execute("UPDATE search_index_state SET source_watermark = ? "
                "WHERE name = 'channels' AND source_watermark = ?", (new, old))


def _m039_drop_prefix_redundant_indexes(conn, cur):
    """Drop six single-column indexes that are strict prefixes of a wider index or of a
    UNIQUE constraint on the same table, so a migrated database carries what a fresh
    create_all() now builds (dev/changelog/692).

    A b-tree on `(a)` can answer nothing a b-tree on `(a, b)` cannot, so none of these buys a
    read; each costs a write on every INSERT/UPDATE of its table. The reason they are being
    removed rather than tolerated is that a redundant prefix index is a DECOY: SQLite can
    prefer it over the wider one. `ix_epg_entries_start_time` was doing exactly that on the
    airing grain - it cannot answer stop_time from the index, so choosing it turned the
    default page from 0.091s into 1.222s, and the edit that tipped the choice was the removal
    of a duplicated ORDER BY term that could not change a single returned row.

    **ix_epg_entries_channel_id is deliberately NOT in this list**, though it is a strict
    prefix of ix_epg_entries_channel_stop. Measured, it is load-bearing: the airing grain's
    group-dedup subquery reads title/start_time/stop_time as well as channel_id, and with
    only the wider index available SQLite builds an AUTOMATIC PARTIAL COVERING INDEX over
    epg_entries on every query rather than using it - 0.098s to 2.914s. The static invariant
    carries it as a measured exemption; the rule is "measure each one", not "prefix indexes
    are always safe to drop".

    DROP INDEX IF EXISTS is idempotent and touches no row data, so this step is re-runnable
    and needs no backfill ledger entry.
    """
    for name in ('ix_epg_entries_start_time',
                 'ix_channels_account_id',
                 'ix_channel_events_channel_id',
                 'ix_channel_tests_channel_id',
                 'ix_channel_group_members_group_id',
                 'ix_ignored_alert_patterns_alert_type'):
        cur.execute(f'DROP INDEX IF EXISTS {name}')


def _m040_channel_lower_name_index(conn, cur):
    """channels: an expression index on (lower(name), id), the channel grain's default sort.

    The first EXPRESSION index in this schema, which is the part to be careful with: SQLite
    matches one by the TEXT of the expression, so `lower(name)` here and
    `func.lower(Channel.name)` in channel_search.py::SORTS are load-bearingly the same
    spelling. `name COLLATE NOCASE` would build a perfectly good index that the planner would
    never once choose.

    Why it earns its 10.1 MB: without it the default landing page sorts every surviving row
    into a temp B-tree before returning the first 100 - 105.5ms against 9.0ms on this
    machine's 138,415 channels. The write side is free in the case that actually repeats,
    because `last_seen_at` is not in the index and a steady-state re-sync touches nothing
    else (dev/changelog/699 has the full before/after, including the ~20s this step itself
    costs once on a database that size).

    CREATE INDEX IF NOT EXISTS is idempotent and moves no row data, so this step is
    re-runnable from the top and needs no backfill-ledger entry (dev/changelog/686).
    """
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_lower_name '
                'ON channels (lower(name), id)')


def _m041_channel_group_model_requires_fresh_db(conn, cur):
    """channel groups: the unified model, which has no upgrade path from an older database.

    The rebuild deletes channel_groups.kind, channel_groups.auto_disable_mismatched and
    channel_group_members.disabled_reason, and adds the two participation columns, the
    format strategy and the channel_group_events table
    (dev/docs/DESIGN-channel-groups-model.md 4). A full wipe was approved instead of a
    migration, deliberately: the columns convert mechanically but the facts they encoded
    do not. Which members a user would record from, and which format a group should be,
    are answers this model wants from measured health data and from the user - inventing
    them from an old status enum would produce exactly the confidently-wrong numbers this
    app exists to refuse.

    So this step migrates nothing and refuses instead. It exists because the alternative
    is worse: without it two different schemas both stamp version 40, an older database
    starts up against code whose models no longer match it, and the first symptom is an
    OperationalError somewhere far from the cause. A refusal that names the problem and
    the fix is the honest failure.
    """
    raise SystemExit(
        'This build of ChannelBin rebuilt the channel group model and cannot upgrade an '
        'existing database (dev/docs/DESIGN-channel-groups-model.md). Start fresh: stop '
        'the app, move dvr.db together with its -wal and -shm files to a backup location '
        '(move, do not delete - it is the only copy of your channel test history), then '
        'start the app and re-add your accounts and groups.'
    )


def _m042_group_muted_warnings(conn, cur):
    """channel_groups: muted_warnings, the per-group set of hidden warning banners.

    A JSON list of database.GROUP_WARNING_KINDS values, NULL when nothing is hidden
    (DESIGN-channel-groups-model.md 16.2, dev/changelog/756). Nullable with no default and
    no backfill: an existing group has hidden nothing, which is exactly what NULL means
    here, so there is no obligation to register and nothing for a resumed run to redo
    (dev/changelog/686).

    ADD COLUMN guarded on PRAGMA table_info is idempotent, so this step is re-runnable
    from the top."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(channel_groups)').fetchall()}
    if 'muted_warnings' not in existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN muted_warnings TEXT')


def _m043_channel_hidden_state(conn, cur):
    """channels: the four hiding columns plus the index every read site filters on.

    `hidden` is the materialized effective answer (app/channel_hiding.py), `hidden_override`
    the human's own force-hide/force-show, `hidden_reason` which source produced the answer,
    and `hidden_deferred` "a source said hide but guide/group membership is keeping this
    visible" (dev/changelog/775).

    No backfill and no obligation to register (dev/changelog/686): an existing channel has
    nobody's hide answer on it, which is exactly what the NOT NULL defaults and a NULL
    override already say. `hidden` therefore starts correct rather than starting wrong and
    waiting for a pass that a crash could skip.

    ADD COLUMN guarded on PRAGMA table_info and CREATE INDEX IF NOT EXISTS are both
    idempotent, so this step is re-runnable from the top."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(channels)').fetchall()}
    for name, decl in (('hidden', 'BOOLEAN NOT NULL DEFAULT 0'),
                       ('hidden_override', 'BOOLEAN'),
                       ('hidden_reason', 'VARCHAR(32)'),
                       ('hidden_deferred', 'BOOLEAN NOT NULL DEFAULT 0')):
        if name not in existing:
            cur.execute(f'ALTER TABLE channels ADD COLUMN {name} {decl}')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_hidden ON channels (hidden)')


def _m044_channel_hide_rules(conn, cur):
    """channel_hide_rules: the blanket GLOB rules over category and channel name.

    Sources 1-3 of the four that stack into `Channel.hidden` (app/channel_hiding.py,
    dev/docs/DESIGN-channel-hiding.md, dev/changelog/776). `account_id` NULL means global.

    No backfill and no obligation to register (dev/changelog/686): a database upgrading to
    this version has no rules, so every channel's existing `hidden` answer - computed from
    the human's override and guide/group protection alone - is already the correct answer
    for an empty rule set. The first rule saved recomputes the table.

    The two UNIQUE indexes are partial on purpose: SQLite treats NULLs as distinct, so a
    single UNIQUE over (account_id, target, pattern) would not stop two identical global
    rules. Splitting on `account_id IS NULL` covers both scopes.

    CREATE TABLE/INDEX IF NOT EXISTS throughout, so this step is re-runnable from the top."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS channel_hide_rules (
            id             INTEGER PRIMARY KEY,
            account_id     INTEGER REFERENCES accounts(id),
            target         VARCHAR(32) NOT NULL,
            pattern        VARCHAR(512) NOT NULL,
            enabled        BOOLEAN NOT NULL DEFAULT 1,
            created_at     DATETIME NOT NULL,
            updated_at     DATETIME,
            match_count    INTEGER,
            deferred_count INTEGER,
            counted_at     DATETIME
        )
    ''')
    cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_hide_rule_scoped '
                'ON channel_hide_rules (account_id, target, pattern) '
                'WHERE account_id IS NOT NULL')
    cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_hide_rule_global '
                'ON channel_hide_rules (target, pattern) WHERE account_id IS NULL')


def _m045_drop_channels_hidden_index(conn, cur):
    """Drop `ix_channels_hidden` and `ix_channels_test_enabled` - two indexes no query uses.

    Neither buys a read. Every SQL predicate on `channels.hidden` asks for the COMMON value
    (`hidden = 0`, "the channels you are offered"), which no index can answer usefully, and
    nothing filters `test_enabled` in SQL at all - every read of that column is Python-side
    over rows already loaded. What they cost is a write on each of 137,144 rows on every
    channel upsert and every hide-rule materialize.

    They are also a latent planner hazard rather than inert. On the isolated shape
    `WHERE hidden=0 ORDER BY lower(name), id LIMIT 100` SQLite prefers a boolean index over
    `ix_channels_lower_name`, cannot then answer the ORDER BY from it, and adds a temp b-tree
    over every row: 135.1 ms against 0.2 ms, measured on the production database with only
    the index choice differing. The channel search's real default query is more predicated
    than that and was measured UNAFFECTED either way (~185 ms with and without), so this
    removes a hazard and a write cost - it is not a speedup, and dev/changelog/781 says so
    rather than claiming one.

    The two boolean-led indexes that DO earn their place are kept, and the difference is
    which value their queries seek: ix_channels_in_guide (6 rows of 137,144 - 0.0 ms against
    171.4 ms without) and ix_channels_is_duplicate_stream_url (1,572 rows - 1.0 ms against
    40.5 ms) both seek the RARE value.

    DROP INDEX IF EXISTS is idempotent, so this step is re-runnable from the top."""
    cur.execute('DROP INDEX IF EXISTS ix_channels_hidden')
    cur.execute('DROP INDEX IF EXISTS ix_channels_test_enabled')


def _m046_account_hidden_channel_count(conn, cur):
    """accounts: hidden_channel_count, how many of this account's channels are currently
    hidden (app/channel_hiding.py, dev/docs/DESIGN-channel-hiding.md). Guarded ADD COLUMN.

    The backfill below is unconditional rather than gated behind the column-just-added
    check above it - deliberately, and without needing the backfill ledger further up this
    file. It is a full recompute (a fresh COUNT, not an increment onto a stored value), so
    running it again on a retried migration is always correct; the ledger exists for
    backfills where that would NOT be true (CLAUDE.md "already done is a fact you
    recorded")."""
    existing = {row[1] for row in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    if 'hidden_channel_count' not in existing:
        cur.execute('ALTER TABLE accounts ADD COLUMN hidden_channel_count INTEGER DEFAULT 0')
    cur.execute('''
        UPDATE accounts SET hidden_channel_count = (
            SELECT COUNT(*) FROM channels
            WHERE channels.account_id = accounts.id AND channels.hidden = 1
        )
    ''')


def _m047_drop_channel_scoped_format_events(conn, cur):
    """Delete the CHANNEL_GROUP_FORMAT_* ChannelEvent rows and every GROUP_FORMAT_MISMATCH
    alert - the wreckage of the per-channel format state, plus a clean slate for the
    per-membership one that replaces it (dev/changelog/789).

    These rows cannot be migrated, and that is the defect rather than a shortcoming of the
    migration: `channel_events` has no group_id, so a row saying "this member's format
    differs from the group's" does not record WHICH group said so. On the database this
    was written against, six channels shared by two groups had accumulated 454 such events
    and 214 undismissed duplicate alerts, all of one flap.

    Deleting loses nothing recoverable. The reconcile engine re-derives the true state per
    group on its next pass - one accurate event and one accurate alert per genuinely
    mismatched membership - so a real mismatch is re-announced within a health check cycle
    rather than lost, and a stale one simply does not come back.

    Re-runnable from the top: a DELETE by predicate is idempotent, so a retry after an
    interrupted run deletes whatever the first attempt did not and needs no entry in the
    backfill ledger above."""
    cur.execute("""
        DELETE FROM channel_events
        WHERE event_type IN ('CHANNEL_GROUP_FORMAT_MISMATCH', 'CHANNEL_GROUP_FORMAT_RESOLVED')
    """)
    events = cur.rowcount
    cur.execute("DELETE FROM alerts WHERE alert_type = 'GROUP_FORMAT_MISMATCH'")
    alerts = cur.rowcount
    if events or alerts:
        log.info('Dropped %d channel-scoped format events and %d format-mismatch alerts; '
                 'the reconcile engine re-derives both per group', events, alerts)


def _m048_channel_standing_index(conn, cur):
    """channels: ix_channels_standing, so the standing breakdown stops scanning the table.

    `channel_search.py::_standing_breakdown_compute()` buckets every channel through one
    ordered CASE and counts the buckets. It reads only narrow columns, but it reads them off
    all 137,283 rows of a 63 MB table, so the SCAN is the cost - not the predicates, which
    were each measured on 2026-07-30 and are already the cheap spelling. That one statement
    is the largest single cost in three of the cells `dev/tools/search_timing_check.py`
    watches, `channels counts no-q` and `channels no-q rows` among them.

    Measured on a copy of the production database, only the index differing: the statement
    goes 181.9 ms -> 99.7 ms (the plan flips to SCAN channels USING COVERING INDEX), and end
    to end over HTTP `channels counts no-q` goes 219.5 ms -> 120.7 ms and `channels no-q
    rows` 268.8 ms -> 168.8 ms. The index is 1.80 MB (dev/changelog/834).

    This is boolean-led, which migration 45 dropped two indexes for being - and the
    difference is that neither of those was ever going to be read the way this one is.
    A boolean index is a decoy when a query SEEKS the common value; this one is never sought
    at all, it is scanned end to end because the CASE has to visit every row anyway. The
    decoy hazard was checked rather than argued: with this index present the default channel
    query, the one migration 45 was worried about, got faster and kept
    `ix_channels_lower_name`.

    CREATE INDEX IF NOT EXISTS is idempotent, so this step is re-runnable from the top."""
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_standing '
                'ON channels (hidden, in_guide, url_normalizable, account_id, health_score)')


def _m049_profile_stall_move_trigger(conn, cur):
    """recording_profiles: stall_move_count/stall_move_window_minutes, the per-profile
    override of the stall-rate demotion trigger (dev/changelog/889), same nullable
    "None = use the global watchdog.* value" convention as the three columns beside them.

    Guarded ADD COLUMN, idempotent. No backfill and no obligation to register
    (dev/changelog/686): NULL is exactly what an existing profile should mean here - it
    inherits the global trigger, which is what it did before the columns existed."""
    existing = {row[1] for row in cur.execute(
        'PRAGMA table_info(recording_profiles)').fetchall()}
    if 'stall_move_count' not in existing:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN stall_move_count INTEGER')
    if 'stall_move_window_minutes' not in existing:
        cur.execute(
            'ALTER TABLE recording_profiles ADD COLUMN stall_move_window_minutes INTEGER')


def _m050_channel_health_exclusions(conn, cur):
    """channel_health_exclusions: the observations a user has taken out of a channel's
    health score, by hand (app/health_recompute.py, dev/changelog/895).

    No backfill and no obligation to register (dev/changelog/686): an upgrading database has
    no exclusions, and "every observation counts" is exactly what its stored scores already
    mean. The first reset or step-back writes the first rows.

    The UNIQUE index is what stops one observation being excluded twice, which would make
    the step-back count disagree with the replay it drives.

    CREATE TABLE/INDEX IF NOT EXISTS throughout, so this step is re-runnable from the top."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS channel_health_exclusions (
            id          INTEGER PRIMARY KEY,
            channel_id  INTEGER NOT NULL REFERENCES channels(id),
            source_kind VARCHAR(32) NOT NULL,
            source_id   INTEGER NOT NULL,
            excluded_at DATETIME NOT NULL,
            action      VARCHAR(16) NOT NULL
        )
    ''')
    cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_health_exclusion '
                'ON channel_health_exclusions (channel_id, source_kind, source_id)')


# The titles app/accounts.py::_do_sync gives these two alerts, which were the counts' only
# record before m051. They name the account rather than its id.
_SKIP_ALERT_TITLE = re.compile(
    r'^(?P<name>.*): skipped (?P<count>\d+) (?:malformed channel URL|duplicate stream ID)\(s\)$')
_SKIP_ALERT_COLUMN = {
    'MALFORMED_CHANNEL_URLS': 'skipped_malformed_urls',
    'DUPLICATE_STREAM_IDS_SKIPPED': 'skipped_duplicate_stream_ids',
}


def _m051_sync_log_skip_counts(conn, cur):
    """account_sync_logs: skipped_malformed_urls/skipped_duplicate_stream_ids, the entries each
    sync's channel upsert skipped, so the account page can show them (dev/changelog/926).

    Backfilled from the alerts through the ledger, because the columns existing is not
    evidence the backfill ran (dev/changelog/686)."""
    existing = {r[1] for r in cur.execute('PRAGMA table_info(account_sync_logs)').fetchall()}
    added = any(col not in existing for col in _SKIP_ALERT_COLUMN.values())
    if added:
        _register_backfill(conn, cur, _BF_SYNC_LOG_SKIP_COUNTS)
    for col in _SKIP_ALERT_COLUMN.values():
        if col not in existing:
            cur.execute(f'ALTER TABLE account_sync_logs ADD COLUMN {col} INTEGER')
    conn.commit()
    if _backfill_needed(cur, _BF_SYNC_LOG_SKIP_COUNTS, added):
        _backfill_sync_log_skip_counts(cur)
        _finish_backfill(conn, cur, _BF_SYNC_LOG_SKIP_COUNTS)


def _backfill_sync_log_skip_counts(cur):
    """Set each sync's counts from the alert it raised. A recompute - every matched column is
    set to the count in its alert's title - so a re-run after an interrupted attempt writes
    the same values. _finish_backfill commits it together with the ledger row.

    The alert fires milliseconds after its sync is stamped complete, so it is matched to its
    account's finished sync nearest in time, within a minute. Anything unmatched stays NULL,
    "not tracked": no alert does not prove nothing was skipped, since an ignored alert writes
    no row and dismissed alerts are pruned after alerts.keep_days. A name two accounts share
    matches neither, and a renamed account's older alerts match nothing."""
    ids_by_name = {}
    for account_id, name in cur.execute('SELECT id, name FROM accounts').fetchall():
        ids_by_name.setdefault(name, []).append(account_id)
    alerts = cur.execute(
        'SELECT alert_type, title, created_at FROM alerts WHERE alert_type IN (?, ?)',
        tuple(_SKIP_ALERT_COLUMN)).fetchall()
    for alert_type, title, created_at in alerts:
        match = _SKIP_ALERT_TITLE.match(title or '')
        account_ids = ids_by_name.get(match.group('name'), []) if match else []
        if len(account_ids) != 1:
            continue
        sync = cur.execute(
            "SELECT id FROM account_sync_logs WHERE account_id = ? "
            "AND status IN ('SUCCESS', 'PARTIAL') "
            "AND abs(julianday(completed_at) - julianday(?)) * 86400 <= 60 "
            "ORDER BY abs(julianday(completed_at) - julianday(?)) LIMIT 1",
            (account_ids[0], created_at, created_at)).fetchone()
        if sync:
            cur.execute(f'UPDATE account_sync_logs SET {_SKIP_ALERT_COLUMN[alert_type]} = ? '
                        'WHERE id = ?', (int(match.group('count')), sync[0]))


def _m052_dismiss_retired_alert_type_rows(conn, cur):
    """Dismiss every open alert of a type nothing raises any more (dev/changelog/928).

    Twelve types stopped being raised when alerts were narrowed to real problems: each
    reported something already shown on the group, recording, account or page it concerns.
    The rows are kept and still render with their label - the history is real - but left
    open they would hold the counter at a number no future event can ever bring down, since
    the code that used to dismiss them is gone too. On the database this was written
    against, all 124 unread WARN alerts were GROUP_FORMAT_MISMATCH.

    Dismissed rather than deleted, and deliberately not marked read: dismissing is the
    action the user would have taken, it is what every other resolution path does, and
    alerts.keep_days prunes dismissed rows on its own schedule. Marking them read would
    claim somebody looked at them.

    Re-runnable from the top: an UPDATE by predicate over the rows still open is idempotent
    - a retry after an interrupted run dismisses whatever the first attempt did not, and
    re-dismisses nothing - so this needs no entry in the backfill ledger above.

    The twelve names are spelled out here rather than read from alerts.RETIRED_ALERT_TYPES
    on purpose. A migration's effect must be what it was when it shipped: if a thirteenth
    type is retired later, this step must not silently start dismissing it as well - that
    belongs to a new migration, whose absence would otherwise be invisible.
    """
    types = [
        'CHANNEL_HIDE_RULES_NOT_APPLIED',
        'DUPLICATE_STREAM_IDS_SKIPPED',
        'GROUP_FORMAT_MISMATCH',
        'GROUP_NO_ELIGIBLE_MEMBER',
        'HEALTH_CHECK_COMPLETE',
        'JOB_SKIPPED',
        'MALFORMED_CHANNEL_URLS',
        'RECORDING_FORMAT_CHANGED',
        'RECORDING_FORMAT_OVERRIDE',
        'SYNC_CHANNELS_MISSING',
        'SYNC_CHANNELS_NEW',
        'SYNC_STREAM_URLS_CONSTRUCTED',
    ]
    placeholders = ','.join('?' * len(types))
    cur.execute(
        'UPDATE alerts SET dismissed_at = ? '
        f'WHERE dismissed_at IS NULL AND alert_type IN ({placeholders})',
        [_utc_stamp(), *types])
    if cur.rowcount:
        log.info('Dismissed %d open alert(s) of types nothing raises any more', cur.rowcount)


def _m053_unlink_stale_recording_references(conn, cur):
    """Unlink the rows still naming a recording they cannot be about (dev/changelog/929).

    recordings.id is a plain INTEGER PRIMARY KEY with no AUTOINCREMENT, so SQLite re-issues
    a deleted row's number to the next recording created. The delete paths used to leave
    alerts - and a pre-check's channel_tests rows - holding that number, so they did not
    dangle: they silently re-attached to whichever unrelated recording inherited it. On the
    database this was written against, two open "move failed" alerts about test recordings
    deleted the day before deep-linked to the two recordings scheduled the next morning
    under the same two ids.

    A row is stale when the recording it names is gone, OR when it predates that
    recording's own created_at - a fact about a recording cannot be older than the
    recording. The second half is what repairs the live rows: their ids exist again, so a
    missing-row check alone would have found nothing at all.

    Open alerts are dismissed as well as unlinked, and an already-dismissed row keeps its
    original timestamp. Re-runnable from the top: nulling the column is what takes a
    repaired row out of the predicate, so a retry after an interrupted run reaches only
    what the first attempt did not.
    """
    cur.execute(
        'UPDATE alerts SET dismissed_at = COALESCE(dismissed_at, ?), recording_id = NULL '
        'WHERE recording_id IS NOT NULL AND ('
        '  recording_id NOT IN (SELECT id FROM recordings)'
        '  OR created_at < (SELECT r.created_at FROM recordings r '
        '                   WHERE r.id = alerts.recording_id))',
        (_utc_stamp(),))
    if cur.rowcount:
        log.info('Unlinked %d alert(s) from a recording they cannot be about', cur.rowcount)

    cur.execute(
        'UPDATE channel_tests SET pre_check_recording_id = NULL '
        'WHERE pre_check_recording_id IS NOT NULL AND ('
        '  pre_check_recording_id NOT IN (SELECT id FROM recordings)'
        '  OR test_started_at < (SELECT r.created_at FROM recordings r '
        '                        WHERE r.id = channel_tests.pre_check_recording_id))')
    if cur.rowcount:
        log.info('Unlinked %d pre-check test(s) from a recording they cannot be about',
                 cur.rowcount)


def _m054_drop_guide_check_retarget_announcement(conn, cur):
    """Remove the one-time TV Guide retarget announcement's leftovers (dev/changelog/931).

    dev/changelog/752 changed what the automatic "TV Guide Channels" health check probes,
    and a startup hook announced that change once - an INFO alert, a group timeline event
    and a log line - gated on a user_prefs row so it could never fire twice. The hook is
    gone: it could only ever fire on an install upgrading across that one version boundary,
    because a database with no groups of the user's own resolves the old and new rules
    identically and stays silent, which is the shape of every fresh install. What it left
    behind is an alert nothing will ever dismiss and a flag guarding a code path that no
    longer exists.

    Deleted rather than dismissed, unlike the retired types of migration 52. Those keep
    their rows because the conditions they described were real and recurring, so the
    history is worth reading. This one announced a single upgrade to the person who
    performed it; once read, it is a release note sitting in the alert list.

    The ChannelGroupEvent it wrote is deliberately NOT removed - a group's Activity
    Timeline is where "what this check tests changed, on this date" belongs, and it costs
    nothing. GROUP_CHECK_TARGETS_CHANGED keeps its label so that row still renders.

    Re-runnable from the top: both statements are deletes by predicate, so a retry after an
    interrupted run removes whatever the first attempt did not, and nothing else.
    """
    cur.execute("DELETE FROM alerts WHERE alert_type = 'HEALTH_CHECK_TARGETS_CHANGED'")
    if cur.rowcount:
        log.info('Removed %d one-time health check retarget alert(s)', cur.rowcount)
    cur.execute("DELETE FROM user_prefs WHERE key = 'guide_check_retarget_announced'")
    if cur.rowcount:
        log.info('Removed the health check retarget announcement flag')


#: The table-constraint primary key SQLAlchemy emits for a model without
#: sqlite_autoincrement, and the inline form it emits with it. AUTOINCREMENT is only legal on
#: the inline spelling, so the rebuild below has to move the clause, not just append a keyword.
_PK_TABLE_CONSTRAINT = '\n\tPRIMARY KEY (id), '
_PK_TABLE_CONSTRAINT_LAST = ', \n\tPRIMARY KEY (id)\n)'
_PK_COLUMN_OLD = 'id INTEGER NOT NULL,'
_PK_COLUMN_NEW = 'id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,'


def _autoincrement_ddl(old_sql: str, table: str, new_name: str) -> str:
    """Rewrite `table`'s stored CREATE TABLE, renamed to `new_name`, so its primary key
    carries AUTOINCREMENT.

    Derived from the DDL actually stored in sqlite_master rather than written out here, so
    the rebuilt table is the source table's own vintage down to the column list, types and
    defaults - nothing to drift out of step with the model, and nothing for a later step that
    adds a column to collide with. The only difference is where the primary key is declared.

    Raises if any edit finds nothing. A rebuild that quietly produced a table without
    AUTOINCREMENT would leave the id still being re-issued while every check for the column's
    presence passed, which is the silent half-success this app refuses on principle.
    """
    header = f'CREATE TABLE {table} ('
    # The primary key is the last clause when the table had no constraint after it at its
    # creation (`accounts` on every install that predates its provider_id foreign key).
    pk_last = old_sql.endswith(_PK_TABLE_CONSTRAINT_LAST)
    if (not old_sql.startswith(header) or _PK_COLUMN_OLD not in old_sql
            or not (pk_last or _PK_TABLE_CONSTRAINT in old_sql)):
        raise RuntimeError(
            f'Cannot rebuild the {table} table with AUTOINCREMENT: its stored CREATE TABLE '
            f'does not carry the expected header and primary key clauses ({header!r}, '
            f'{_PK_COLUMN_OLD!r} and {_PK_TABLE_CONSTRAINT.strip()!r}). Stored DDL:\n{old_sql}')
    new_sql = f'CREATE TABLE {new_name} (' + old_sql[len(header):]
    new_sql = new_sql.replace(_PK_COLUMN_OLD, _PK_COLUMN_NEW, 1)
    if pk_last:
        return new_sql[:-len(_PK_TABLE_CONSTRAINT_LAST)] + '\n)'
    return new_sql.replace(_PK_TABLE_CONSTRAINT, '', 1)


def _rebuild_with_autoincrement(conn, cur, table: str):
    """Rebuild `table` with AUTOINCREMENT by SQLite's documented copy/drop/rename procedure.
    Shared by every step that retires a table's deleted ids (55, 77, 78); migration 55's
    docstring carries the reasoning for each load-bearing detail.

    The table's own indexes go with the DROP, so their stored CREATE INDEX statements are
    read first and re-run after the rename - the rename keeps their names free. Autoindexes
    (NULL sql) are rebuilt by the CREATE TABLE itself. Nothing in this app declares a trigger
    or a view, which is why neither is carried.

    Idempotent: a table already carrying AUTOINCREMENT, or one that does not exist (a fresh
    create_all() build is already in the current shape), is left alone.
    """
    row = cur.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if row is None:
        return
    old_sql = row[0]
    if 'AUTOINCREMENT' in old_sql:
        return

    tmp_name = f'{table}_autoinc_new'
    copied, carried = _rebuild_table(conn, cur, table, _autoincrement_ddl(old_sql, table, tmp_name),
                                     tmp_name)
    log.info('Rebuilt the %s table with AUTOINCREMENT (%d row(s), %d index(es) carried over); '
             'a deleted id is no longer re-issued', table, copied, carried)


def _rebuild_table(conn, cur, table: str, new_sql: str, tmp_name: str):
    """SQLite's documented copy/drop/rename rebuild of `table` into the shape `new_sql`
    declares (a CREATE TABLE of `tmp_name`): every column copied by name, the table's own
    indexes re-run after the rename. The one way this module changes a column's DDL - a
    primary key's AUTOINCREMENT, a column DEFAULT - since ALTER TABLE cannot. Returns
    (rows copied, indexes carried). The caller logs what it rebuilt and why."""
    columns = ', '.join(f'"{r[1]}"' for r in cur.execute(f'PRAGMA table_info({table})'))
    index_sql = [r[0] for r in cur.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL "
        "ORDER BY name", (table,))]

    if not conn.in_transaction:
        cur.execute('BEGIN')
    cur.execute(new_sql)
    cur.execute(f'INSERT INTO {tmp_name} ({columns}) SELECT {columns} FROM {table}')
    copied = cur.rowcount
    cur.execute(f'DROP TABLE {table}')
    cur.execute(f'ALTER TABLE {tmp_name} RENAME TO {table}')
    for sql in index_sql:
        cur.execute(sql)
    return copied, len(index_sql)


def _m055_recordings_autoincrement(conn, cur):
    """Rebuild `recordings` with AUTOINCREMENT so a deleted id is never re-issued.

    SQLite issues max(id)+1 for a plain INTEGER PRIMARY KEY, so deleting the newest recording
    and creating another hands the new one the old one's number. Anything still holding that
    number does not dangle - it silently re-attaches and describes the wrong recording. Two
    open alerts about deleted test recordings deep-linked to the recordings that inherited
    their ids (dev/changelog/929, which unlinked them, and migration 53, which repaired the
    rows already stored). This closes the reuse itself, for every consumer of a recording id
    that has not been written yet.

    SQLite cannot add AUTOINCREMENT in place, so this is the documented copy/drop/rename
    rebuild. Three things about it are load-bearing:

    * **The explicit BEGIN.** Python's sqlite3 driver opens a transaction for INSERT but not
      for DDL, so without this the CREATE of the temporary table commits on its own. An
      interrupted rebuild then leaves recordings_autoinc_new behind - and the retry dies on
      "table already exists", which aborts startup with no way past it short of dropping the
      table by hand. `recordings` itself survives either way, because the copy's implicit
      transaction covers the DROP; it is the upgrade's ability to restart itself that the
      BEGIN buys. Measured on this machine both ways round (dev/changelog/937). The runner's
      own rollback-on-failure only reaches this step because the step opens the transaction;
      PRAGMA user_version is transactional too, so the stamp commits with the rebuild rather
      than after it.
    * **sqlite_sequence needs no seeding.** Copying the rows with their explicit ids leaves
      the sequence at the highest id present, so every id up to it is retired - gaps left by
      recordings deleted from the middle included. What it cannot cover is an id deleted from
      the TOP before this ran: migration 53 unlinked the rows that named it and the cascaded
      ones went with the recording, so nothing in the database remembers it existed and it
      can be issued once more. That residual is what detach_recording_references() covers,
      which is why both halves stay. Seeding by hand would only help if the rows were being
      discarded rather than copied.
    * **No indexes, triggers or views to recreate.** `recordings` carries none. The shared
      rebuild still carries any index a table has, for the steps that followed this one.

    The rename leaves the stored DDL reading `CREATE TABLE "recordings"` where a fresh
    create_all() build reads it unquoted - SQLite's own spelling of the identifier it just
    rewrote, identical in every other character. Unavoidable, since the rename is what the
    rebuild is made of.

    Foreign keys are off in this app, so the referencing tables (recording_events,
    recording_segments, channel_tests.pre_check_recording_id, alerts.recording_id) are
    untouched by the drop and keep pointing at `recordings` across the rename - their FK
    clauses name the table, and nothing references the temporary name.

    Idempotent: a table already carrying AUTOINCREMENT is left alone.
    """
    _rebuild_with_autoincrement(conn, cur, 'recordings')


def _m056_segment_content_duration(conn, cur):
    """recording_segments: content_duration_seconds - how many seconds of content the
    segment's finished file holds, ffprobed once at concat time (app/concatenator.py).
    Compared against the segment's own wall clock it shows a feed delivering faster or
    slower than real time (dev/changelog/942).

    No backfill, deliberately. The segment .ts files are deleted after a successful
    conversion, so the only remaining source for an existing row is ffmpeg's last
    `time=` progress line inside the stored capture_stderr diagnostic - a regex over a
    tail that read_stderr_tail may have truncated. Filling the column from that would put
    two measurement methods of different precision behind one name, and a NULL that means
    "not measured" is worth more than a number nobody can reproduce."""
    seg_cols = [r[1] for r in cur.execute('PRAGMA table_info(recording_segments)').fetchall()]
    if 'content_duration_seconds' not in seg_cols:
        cur.execute('ALTER TABLE recording_segments ADD COLUMN content_duration_seconds FLOAT')
    conn.commit()


def _m057_analysis_completion_stamp(conn, cur):
    """recordings: analysis_completed_at - the recorded fact that the post-capture analysis
    phase finished, so a service restart resumes at the conversion instead of re-probing the
    whole file and blending a duplicate capture-quality observation into the channel's health
    score (dev/changelog/951).

    The backfill keys on capture_quality_breakdown, which is the column the phase's final
    commit writes. That artifact is deliberately NOT what the running app gates on - it is
    absent whenever recording.gather_health_data is off, which is why the stamp exists - but
    for rows written before this column existed it is the only evidence there is, and it is
    exact in the one direction that matters: a row carrying it reached the end of the phase.
    Leaving those rows NULL is not the neutral choice - the two recordings still parked in
    ANALYZING when this shipped would have re-analyzed and re-blended on the very next
    restart, re-corrupting the scores this same migration's repair obligation exists to fix.

    The stamp's value is the recording's last POSTCAPTURE_ANALYSIS_STARTED event, the closest
    recorded moment to the completion nobody wrote down; it is never later than the true one.
    """
    rec_cols = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    added = False
    if 'analysis_completed_at' not in rec_cols:
        _register_backfill(conn, cur, _BF_ANALYSIS_COMPLETED)
        cur.execute('ALTER TABLE recordings ADD COLUMN analysis_completed_at DATETIME')
        added = True
    if _backfill_needed(cur, _BF_ANALYSIS_COMPLETED, added):
        cur.execute(
            'UPDATE recordings SET analysis_completed_at = COALESCE('
            '  (SELECT MAX(e.timestamp) FROM recording_events e '
            '    WHERE e.recording_id = recordings.id '
            "      AND e.event_type = 'POSTCAPTURE_ANALYSIS_STARTED'), "
            '  completed_at, ?) '
            'WHERE capture_quality_breakdown IS NOT NULL '
            '  AND analysis_completed_at IS NULL', (_utc_stamp(),))
        _finish_backfill(conn, cur, _BF_ANALYSIS_COMPLETED)

    # The scores already double-counted cannot be repaired from here: undoing a blend is a
    # full replay of the channel's observation ledger, which is ORM code (health_score is a
    # lossy exponential average - nothing can be subtracted back out of it). So this step
    # records the obligation and create_app() discharges it once the ORM is up.
    _register_backfill(conn, cur, _BF_DUPLICATE_CAPTURE_CORRECTIONS)
    conn.commit()


def _m058_postprocess_waiting_stamp(conn, cur):
    """recordings: postprocess_waiting_since - when this recording's post-processing parked
    itself to let another recording have the local CPU and disk, NULL while it is working.
    It is what lets tools/check_busy.py tell a parked recording from a working one, which it
    cannot do from status alone (dev/changelog/952).

    No backfill: NULL already means "not waiting", which is true of every row that exists
    when this runs. A row genuinely parked at upgrade time is mid-flight in a process this
    migration is about to replace, and the startup sweep clears the column for those anyway.
    """
    rec_cols = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'postprocess_waiting_since' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN postprocess_waiting_since DATETIME')
    conn.commit()


def _m059_postprocess_waiting_blocker(conn, cur):
    """recordings: postprocess_waiting_on_name / postprocess_waiting_on_state - who the park
    recorded by migration 58 is waiting on, and what that recording was doing.

    The wait was already recorded; only the pages could not say what it was for, so a parked
    recording kept describing the phase it had stopped in (dev/changelog/954).

    No backfill, for the same reason 58 has none: NULL beside a NULL
    postprocess_waiting_since means "not waiting", which is true of every row at upgrade
    time, and the startup sweep clears all three together for anything mid-flight.
    """
    rec_cols = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'postprocess_waiting_on_name' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN postprocess_waiting_on_name VARCHAR(500)')
    if 'postprocess_waiting_on_state' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN postprocess_waiting_on_state VARCHAR(200)')
    conn.commit()


def _m060_conversion_parts_checkpoint(conn, cur):
    """recordings: conversion_parts_done / conversion_source_covered_seconds /
    conversion_source_complete / conversion_parts_signature - the recorded checkpoint that
    lets a killed re-encode resume where it stopped instead of starting over
    (dev/changelog/955).

    No backfill, and the defaults are what make that safe: 0 parts covering NULL seconds is
    "nothing is checkpointed", which is true of every row that exists when this runs. A row
    genuinely mid-conversion at upgrade time was converting under the old whole-file command,
    so its partial has no moov atom and is not a checkpoint under any reading - it re-encodes
    from the start exactly as it would have before, which is the behavior this migration is
    replacing rather than a regression from it.
    """
    rec_cols = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'conversion_parts_done' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN conversion_parts_done INTEGER DEFAULT 0')
    if 'conversion_source_covered_seconds' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN conversion_source_covered_seconds FLOAT')
    if 'conversion_source_complete' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN conversion_source_complete BOOLEAN DEFAULT 0')
    if 'conversion_parts_signature' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN conversion_parts_signature VARCHAR(64)')
    conn.commit()


def _m061_segment_exclusion(conn, cur):
    """recording_segments: excluded_reason, and its two Recording-level rollups
    discarded_segment_count / discarded_seconds - a segment that was captured but kept out
    of the final file, because the provider served its "channel offline" placeholder clip
    instead of the channel (dev/changelog/957).

    No backfill, and this is the case where that is a substantive choice rather than a
    convenience. The rows a backfill would want are identifiable - a segment whose
    content_duration_seconds dwarfs its wall clock and which exited 0 - but those recordings
    have already been joined, converted and had their segment files deleted, so marking a
    row excluded now would change what covered_capture_seconds and the capture gap report
    about a file that demonstrably does contain those minutes. A NULL here means "not
    evaluated", which is the truth for every row that predates the detector, and the
    finished artifact keeps being described honestly.
    """
    seg_cols = [r[1] for r in cur.execute('PRAGMA table_info(recording_segments)').fetchall()]
    if 'excluded_reason' not in seg_cols:
        cur.execute('ALTER TABLE recording_segments ADD COLUMN excluded_reason VARCHAR(64)')
    rec_cols = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'discarded_segment_count' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN discarded_segment_count INTEGER')
    if 'discarded_seconds' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN discarded_seconds FLOAT')
    conn.commit()


def _m062_fast_delivery_rollup(conn, cur):
    """recordings: fast_delivery_segment_count / fast_delivery_seconds - how many joined
    segments delivered more content than the seconds they ran for, and how much of the
    finished file came from them (dev/changelog/966).

    No backfill, for the same reason migration 61 gave and one more. The rows are derivable
    (content_duration_seconds minus the segment's wall span), but the number is only
    meaningful against the threshold in force when the join ran, and every recording old
    enough to need a backfill was already presented to the user as clean. NULL means "not
    evaluated", which is true of every row captured before the check existed; 0 means the
    join looked and found none, which is a different answer and is only ever written by
    code that actually looked.
    """
    rec_cols = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'fast_delivery_segment_count' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN fast_delivery_segment_count INTEGER')
    if 'fast_delivery_seconds' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN fast_delivery_seconds FLOAT')
    conn.commit()


def _m063_channel_pace_realtime(conn, cur):
    """channels: pace_realtime, the per-channel answer to "read this stream at real-time
    speed" (dev/changelog/997).

    No backfill: NULL means "follow ffmpeg.pace_realtime in Settings", which is exactly how
    every existing channel behaved before the column existed.
    """
    ch_cols = [r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()]
    if 'pace_realtime' not in ch_cols:
        cur.execute('ALTER TABLE channels ADD COLUMN pace_realtime BOOLEAN')
    conn.commit()


def _m064_account_stat_ledger(conn, cur):
    """account_stat_days + account_stat_state: the per-account per-day ledger behind the
    Accounts pages' usage numbers (app/account_stats.py, dev/changelog/1028).

    No backfill here and no obligation to register: the ledger is filled by
    `account_stats.refresh_ledger()` from its own watermarks, which start at 0, so the first
    page load (or the hourly fold) after the upgrade reads the whole history. The watermark
    row is the record of progress; an empty table with no state row simply means "nothing
    folded yet", which is true.

    CREATE TABLE/INDEX IF NOT EXISTS throughout, so this step is re-runnable from the top."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS account_stat_days (
            id              INTEGER PRIMARY KEY,
            account_id      INTEGER REFERENCES accounts(id),
            lineup_id       INTEGER,
            day             VARCHAR(10) NOT NULL,
            capture_seconds FLOAT NOT NULL,
            segments        INTEGER NOT NULL,
            recordings      INTEGER NOT NULL,
            stalls          INTEGER NOT NULL,
            checks_passed   INTEGER NOT NULL,
            checks_failed   INTEGER NOT NULL,
            failovers_away  INTEGER NOT NULL,
            CONSTRAINT uq_account_stat_day UNIQUE (account_id, day),
            CONSTRAINT uq_account_stat_lineup_day UNIQUE (lineup_id, day),
            CONSTRAINT ck_account_stat_days_one_owner
                CHECK ((account_id IS NULL) != (lineup_id IS NULL))
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS account_stat_state (
            id                 INTEGER PRIMARY KEY,
            segment_watermark  INTEGER NOT NULL,
            test_watermark     INTEGER NOT NULL,
            event_watermark    INTEGER NOT NULL,
            tz_name            VARCHAR(64),
            refreshed_at       DATETIME,
            rebuild_started_at DATETIME,
            rebuilt_at         DATETIME
        )
    ''')
    conn.commit()


def _m065_channel_account_epg_index(conn, cur):
    """channels: ix_channels_account_epg, so the Accounts list's per-account EPG coverage
    count is answered from an index instead of every channel row. Measured on a copy of the
    production database (139,101 channels): 162 ms -> 23 ms for the statement; the index
    took 0.19 s to build there (dev/changelog/1029).

    CREATE INDEX IF NOT EXISTS is idempotent, so this step is re-runnable from the top."""
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_account_epg '
                'ON channels (account_id, epg_channel_id)')
    conn.commit()


def _m066_recording_cancel_reason(conn, cur):
    """recordings: cancel_reason, the enumerated answer to why a row is ABORTED.

    No backfill. NULL means a row cancelled before the vocabulary existed, and the detail
    page's CANCELLED strip reads those off the disk rather than guessing - the cancel
    reason is not recoverable from a row's own columns, and inferring one from an event's
    prose would invent history (dev/changelog/1054).

    Column-presence guarded, so this step is re-runnable from the top."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'cancel_reason' not in existing:
        cur.execute('ALTER TABLE recordings ADD COLUMN cancel_reason VARCHAR(64)')
    conn.commit()


def _m067_recording_metadata_snapshot(conn, cur):
    """recordings: metadata_description/_category/_rating + metadata_locked.

    No backfill, and that is the honest answer rather than a shortcut. The values come
    off epg_entries, which epg.epg_keep_days deletes within a day of a program airing, so
    a backfill would reach only the handful of recordings whose listing happens to survive
    and would look like it had done the whole job. Recordings still SCHEDULED when this
    lands need no backfill at all - the record-start refresh in recorder.start_recording()
    fills them in on the way past (dev/changelog/1055).

    Column-presence guarded, so this step is re-runnable from the top."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'metadata_description' not in existing:
        cur.execute('ALTER TABLE recordings ADD COLUMN metadata_description TEXT')
    if 'metadata_category' not in existing:
        cur.execute('ALTER TABLE recordings ADD COLUMN metadata_category VARCHAR(255)')
    if 'metadata_rating' not in existing:
        cur.execute('ALTER TABLE recordings ADD COLUMN metadata_rating VARCHAR(64)')
    if 'metadata_locked' not in existing:
        cur.execute('ALTER TABLE recordings ADD COLUMN metadata_locked '
                    'BOOLEAN NOT NULL DEFAULT 0')
    conn.commit()


def _m068_profile_metadata_sidecar(conn, cur):
    """recording_profiles: metadata_sidecar_enabled, the tri-state per-profile override of
    recording.metadata_sidecar.enabled.

    Nullable with no default on purpose: NULL means "inherit the global setting", which is
    what every existing profile should do when this lands. A DEFAULT 0 here would read as
    "this profile has turned the feature off", so every profile would keep the feature off
    for its recordings after the user switched it on globally (dev/changelog/1057).

    Column-presence guarded, so this step is re-runnable from the top."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(recording_profiles)').fetchall()]
    if 'metadata_sidecar_enabled' not in existing:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN metadata_sidecar_enabled BOOLEAN')
    conn.commit()


def _m069_recording_metadata_edit(conn, cur):
    """recordings: metadata_title + metadata_sidecar_enabled, the two columns the
    preview-and-correct surface writes (dev/changelog/1058).

    Both nullable with no default, and for the same reason as migration 68's column above:
    NULL is the meaningful resting state. metadata_title NULL means "derive the written
    title from program_title and program_sub_title", which is what every recording made
    before this did and should keep doing; metadata_sidecar_enabled NULL means "inherit the
    profile, and through it the global setting". A DEFAULT on either would turn an absence
    into an answer the user never gave, on every existing row at once.

    No backfill, so no entry in the obligation ledger: there is nothing to compute here,
    only two columns to add.

    Column-presence guarded, so this step is re-runnable from the top."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'metadata_title' not in existing:
        cur.execute('ALTER TABLE recordings ADD COLUMN metadata_title VARCHAR(512)')
    if 'metadata_sidecar_enabled' not in existing:
        cur.execute('ALTER TABLE recordings ADD COLUMN metadata_sidecar_enabled BOOLEAN')
    conn.commit()


def _m070_profile_poster(conn, cur):
    """recording_profiles: poster_file + poster_width + poster_height, the poster image a
    profile can pin for every recording made under it (dev/changelog/1059).

    All three nullable with no default: NULL on poster_file is the resting state, "no
    pinned poster, use the captured frame", which is what every existing profile does. The
    size columns exist because the profiles page displays them and would otherwise have to
    open each poster file per row.

    No backfill, so no entry in the obligation ledger. Column-presence guarded, so this
    step is re-runnable from the top."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(recording_profiles)').fetchall()]
    if 'poster_file' not in existing:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN poster_file VARCHAR(255)')
    if 'poster_width' not in existing:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN poster_width INTEGER')
    if 'poster_height' not in existing:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN poster_height INTEGER')
    conn.commit()


def _m071_one_check_per_group(conn, cur):
    """Every stored group carries exactly one health check, and the `health_check_only`
    format strategy is gone (dev/changelog/1077, DESIGN-channel-groups-model.md 4.4, 6).

    Three things, then the index that makes the first permanent:

    1. `format_strategy='health_check_only'` becomes `highest_score`, the new default.
       Whether a group records is a fact about its members (one has Recording on), never
       a stored value the switches could contradict.
    2. A non-system group with no job gets one - QUEUED, named `<group> - health check`,
       no schedule - exactly what channel_groups.build_group_with_members() mints now.
    3. A group with more than one job keeps ONE: the one with a live schedule, else the
       most recently completed, else the newest. The losers' channel_tests rows are
       re-pointed at the kept job so no history is lost, then the loser rows go, along
       with any APScheduler entry a loser still held.
    4. UNIQUE INDEX on on_demand_test_jobs.group_id.

    Deliberately blunt: there are two databases in the world and both belong to the one
    user. Every part is re-runnable from the top - a group already at one job is not
    touched - and a WARNING names each group this changed, because a check that was
    merged away is a thing its owner must not have to infer."""
    rewritten = cur.execute(
        "UPDATE channel_groups SET format_strategy='highest_score' "
        "WHERE format_strategy='health_check_only'").rowcount
    if rewritten:
        log.warning('Migration 71: %d group(s) moved off the retired health_check_only '
                    'strategy to highest_score; whether a group records is now read from '
                    'its members alone', rewritten)

    # The column goes in step 199, with the one group it was ever set on (dev/changelog/2259).
    where = 'WHERE is_system=0 ' if _has_column(cur, 'channel_groups', 'is_system') else ''
    groups = cur.execute(f'SELECT id, name FROM channel_groups {where}ORDER BY id').fetchall()
    jobs_by_group = {}
    for row in cur.execute(
            'SELECT id, group_id, status, recurring, recur_paused, completed_at, '
            'scheduler_job_id FROM on_demand_test_jobs WHERE is_system=0 '
            'AND group_id IS NOT NULL ORDER BY id').fetchall():
        jobs_by_group.setdefault(row[1], []).append(row)

    has_jobstore = cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='apscheduler_jobs'"
    ).fetchone() is not None

    for gid, name in groups:
        jobs = jobs_by_group.get(gid, [])
        if not jobs:
            cur.execute(
                'INSERT INTO on_demand_test_jobs (name, is_system, status, created_at, '
                'recurring, recur_paused, recur_use_window, group_id) '
                "VALUES (?, 0, 'QUEUED', CURRENT_TIMESTAMP, 0, 0, 0, ?)",
                (f'{name} - health check', gid))
            log.warning('Migration 71: group "%s" (id %d) had no health check; one was '
                        'created with no schedule', name, gid)
            continue
        if len(jobs) == 1:
            continue

        def _rank(j):
            _id, _gid, status, recurring, paused, completed_at, _sid = j
            live = status == 'SCHEDULED' and not paused
            return (1 if live else 0, completed_at or '', _id)
        kept = max(jobs, key=_rank)
        losers = [j for j in jobs if j[0] != kept[0]]
        for loser in losers:
            cur.execute('UPDATE channel_tests SET job_id=? WHERE job_id=?',
                        (kept[0], loser[0]))
            if has_jobstore and loser[6]:
                cur.execute('DELETE FROM apscheduler_jobs WHERE id=?', (loser[6],))
            cur.execute('DELETE FROM on_demand_test_jobs WHERE id=?', (loser[0],))
        log.warning('Migration 71: group "%s" (id %d) carried %d health checks; kept job '
                    '%d and merged the test history of job(s) %s into it',
                    name, gid, len(jobs), kept[0],
                    ', '.join(str(j[0]) for j in losers))

    cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_on_demand_test_jobs_group '
                'ON on_demand_test_jobs (group_id)')
    conn.commit()



#: The alert types migration 72 retired, dismissed by it. Spelled out for the reason _m052
#: gives, and named so the retired-types tripwire test can read what 72 covers.
_M072_RETIRED_ALERT_TYPES = ('SYNC_EPG_FETCH_FAILED', 'SYNC_EPG_COLLAPSE_REFUSED',
                             'SYNC_EPG_IMPORT_TRUNCATED')


def _m072_epg_sources(conn, cur):
    """EPG sources (DESIGN-epg-sources.md §10, dev/changelog/1101): four new tables plus the
    user-key table, `epg_entries.source_id`, `channels.epg_source_id` and
    `channels.epg_source_override_id`, and every existing account's EPG turned into a source.

    1. Tables and columns, all guarded, so the schema half is re-runnable from the top.
    2. The backfill obligation is registered BEFORE the first data write (dev/changelog/686),
       so an interrupted upgrade is retried rather than inferred complete.
    3. Every Xtream account gets a `provider` source; every M3U account with an `epg_url`
       gets a `url` source carrying it. INSERT ... WHERE NOT EXISTS on the owner, with a
       priority-1 subscription the same way.
    4. `epg_entries.source_id` is stamped per account, only where still NULL.
    5. `channels.epg_source_id` is recomputed from scratch: the source for a channel holding
       at least one row, NULL for the rest - never incremented.
    6. Open SYNC_EPG_* alerts are dismissed: nothing raises those types any more, and the
       per-source EPG_SOURCE_* types replace them. Spelled out rather than read from
       alerts.RETIRED_ALERT_TYPES, for the reason _m052 gives.

    Rows on an M3U account with no `epg_url` cannot exist (nothing imports for it) and are
    left NULL and counted in the log if they somehow do. A fresh database never runs this:
    create_all() builds the tables and there is nothing to backfill.
    """
    # Dead on every real database (create_all() builds the table first) and held to the model
    # by MigrationCreateTableParityTests, so it carries the owner columns step 148's rebuild
    # gave the table rather than an ADD COLUMN could.
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_sources (
            id                     INTEGER PRIMARY KEY,
            kind                   VARCHAR(16) NOT NULL,
            name                   VARCHAR(255) NOT NULL,
            owner_account_id       INTEGER REFERENCES accounts(id),
            owner_provider_id      INTEGER REFERENCES providers(id),
            is_account_guide       BOOLEAN DEFAULT 0 NOT NULL,
            url                    VARCHAR(2048),
            refresh_interval_hours INTEGER,
            enabled                BOOLEAN DEFAULT 1 NOT NULL,
            last_refresh_at        DATETIME,
            last_success_at        DATETIME,
            last_status            VARCHAR(16),
            last_error             TEXT,
            entry_count            INTEGER DEFAULT 0 NOT NULL,
            channel_count          INTEGER DEFAULT 0 NOT NULL,
            active_channel_count   INTEGER DEFAULT 0 NOT NULL,
            created_at             DATETIME,
            updated_at             DATETIME
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_sources_owner_account_id '
                'ON epg_sources (owner_account_id)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_source_subscriptions (
            id         INTEGER PRIMARY KEY,
            source_id  INTEGER NOT NULL REFERENCES epg_sources(id),
            account_id INTEGER NOT NULL REFERENCES accounts(id),
            priority   INTEGER NOT NULL,
            CONSTRAINT uq_epg_sub_source_account UNIQUE (source_id, account_id),
            CONSTRAINT uq_epg_sub_account_priority UNIQUE (account_id, priority)
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_source_channels (
            id              INTEGER PRIMARY KEY,
            source_id       INTEGER NOT NULL REFERENCES epg_sources(id),
            xml_id          VARCHAR(255) NOT NULL,
            display_names   TEXT,
            entry_count     INTEGER NOT NULL,
            distinct_titles INTEGER NOT NULL,
            sole_title      VARCHAR(512),
            horizon_until   DATETIME,
            CONSTRAINT uq_epg_source_channel UNIQUE (source_id, xml_id)
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_source_channels_count '
                'ON epg_source_channels (source_id, entry_count)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_alternate_entries (
            id          INTEGER PRIMARY KEY,
            source_id   INTEGER NOT NULL REFERENCES epg_sources(id),
            provider_channel_id INTEGER NOT NULL,
            title       VARCHAR(512) NOT NULL,
            sub_title   VARCHAR(512),
            description TEXT,
            start_time  DATETIME NOT NULL,
            stop_time   DATETIME NOT NULL,
            category    VARCHAR(255),
            rating      VARCHAR(64),
            is_live     BOOLEAN,
            is_new      BOOLEAN
        )
    ''')
    # The table names a provider channel since migration 180, which builds its indexes; this
    # one exists only on a database still in the older shape.
    if _has_column(cur, 'epg_alternate_entries', 'channel_id'):
        cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_alt_source_channel '
                    'ON epg_alternate_entries (source_id, channel_id)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_channel_keys (
            id         INTEGER PRIMARY KEY,
            provider_channel_id INTEGER NOT NULL,
            source_id  INTEGER NOT NULL REFERENCES epg_sources(id),
            key        VARCHAR(255),
            origin     VARCHAR(16) NOT NULL,
            status     VARCHAR(16) NOT NULL,
            matched_on VARCHAR(512),
            created_at DATETIME,
            updated_at DATETIME,
            CONSTRAINT uq_epg_channel_key UNIQUE (provider_channel_id, source_id)
        )
    ''')
    conn.commit()

    registered_now = not _backfill_pending(cur, _BF_EPG_SOURCES)
    _register_backfill(conn, cur, _BF_EPG_SOURCES)

    entry_cols = [r[1] for r in cur.execute('PRAGMA table_info(epg_entries)').fetchall()]
    if 'source_id' not in entry_cols:
        cur.execute('ALTER TABLE epg_entries ADD COLUMN source_id INTEGER '
                    'REFERENCES epg_sources(id)')
    channel_cols = [r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()]
    if 'epg_source_id' not in channel_cols:
        cur.execute('ALTER TABLE channels ADD COLUMN epg_source_id INTEGER '
                    'REFERENCES epg_sources(id)')
    if 'epg_source_override_id' not in channel_cols:
        cur.execute('ALTER TABLE channels ADD COLUMN epg_source_override_id INTEGER '
                    'REFERENCES epg_sources(id)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_entries_source '
                'ON epg_entries (source_id, stop_time)')
    conn.commit()

    if not _backfill_needed(cur, _BF_EPG_SOURCES, registered_now):
        return

    # The default names spelled out rather than read from epg_sources.default_source_name(),
    # so this step's output stays what it was when it shipped (module docstring).
    default_name = {'provider': '{} provider guide', 'url': '{} XMLTV'}
    now = _utc_stamp()
    accounts = cur.execute(
        'SELECT id, name, account_type, epg_url FROM accounts ORDER BY id').fetchall()
    for account_id, name, account_type, epg_url in accounts:
        if account_type == 'xtream':
            kind, url = 'provider', None
        elif (epg_url or '').strip():
            kind, url = 'url', epg_url
        else:
            continue
        cur.execute(
            'INSERT INTO epg_sources (kind, name, owner_account_id, url, enabled, '
            'entry_count, channel_count, active_channel_count, created_at, updated_at) '
            'SELECT ?, ?, ?, ?, 1, 0, 0, 0, ?, ? WHERE NOT EXISTS '
            '(SELECT 1 FROM epg_sources WHERE owner_account_id = ? AND kind = ?)',
            (kind, default_name[kind].format(name), account_id, url, now, now,
             account_id, kind))
        source_id = cur.execute(
            'SELECT id FROM epg_sources WHERE owner_account_id = ? AND kind = ?',
            (account_id, kind)).fetchone()[0]
        cur.execute(
            'INSERT INTO epg_source_subscriptions (source_id, account_id, priority) '
            'SELECT ?, ?, 1 WHERE NOT EXISTS (SELECT 1 FROM epg_source_subscriptions '
            'WHERE account_id = ?)', (source_id, account_id, account_id))
        cur.execute(
            'UPDATE epg_entries SET source_id = ? WHERE source_id IS NULL AND channel_id IN '
            '(SELECT id FROM channels WHERE account_id = ?)', (source_id, account_id))
        cur.execute(
            'UPDATE channels SET epg_source_id = CASE WHEN EXISTS (SELECT 1 FROM epg_entries e '
            'WHERE e.channel_id = channels.id) THEN ? ELSE NULL END WHERE account_id = ?',
            (source_id, account_id))
        cur.execute(
            'UPDATE epg_sources SET '
            'entry_count = (SELECT COUNT(*) FROM epg_entries WHERE source_id = ?), '
            'active_channel_count = (SELECT COUNT(*) FROM channels WHERE epg_source_id = ?), '
            'channel_count = (SELECT COUNT(*) FROM channels WHERE epg_source_id = ?) '
            'WHERE id = ?', (source_id, source_id, source_id, source_id))
        conn.commit()

    orphaned = cur.execute(
        'SELECT COUNT(*) FROM epg_entries WHERE source_id IS NULL').fetchone()[0]
    if orphaned:
        log.warning('Migration 72: %d EPG entries belong to an account with no EPG source '
                    'and were left without one', orphaned)

    cur.execute('UPDATE alerts SET dismissed_at = ? WHERE dismissed_at IS NULL '
                'AND alert_type IN (?, ?, ?)', [now, *_M072_RETIRED_ALERT_TYPES])
    if cur.rowcount:
        log.info('Migration 72: dismissed %d open per-account EPG alert(s); EPG failures are '
                 'now alerted per source', cur.rowcount)
    conn.commit()
    _finish_backfill(conn, cur, _BF_EPG_SOURCES)


def _m073_epg_source_refreshing(conn, cur):
    """epg_sources.refresh_started_at: set while a refresh of the source runs, so the
    restart guard can refuse to kill one halfway through its import (dev/changelog/1104).
    Nullable, no backfill, column-presence guarded - re-runnable from the top."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(epg_sources)').fetchall()]
    if 'refresh_started_at' not in existing:
        cur.execute('ALTER TABLE epg_sources ADD COLUMN refresh_started_at DATETIME')
    conn.commit()


def _m074_epg_directory_upcoming(conn, cur):
    """epg_source_channels.upcoming_titles: the next few programs a channel lists in its
    source's file, so the name-match review page can show a person which channel a proposal
    is (DESIGN-epg-sources.md §7.5, dev/changelog/1105). The directory is rewritten in full
    at every import, so there is nothing to backfill; column-presence guarded."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(epg_source_channels)').fetchall()]
    if 'upcoming_titles' not in existing:
        cur.execute('ALTER TABLE epg_source_channels ADD COLUMN upcoming_titles TEXT')
    conn.commit()


def _m075_group_guide_listings(conn, cur):
    """channel_groups.guide_listings_channel_id: the member whose listings fill a group's
    guide row when the user pins one (dev/changelog/1116). Nullable with no backfill - NULL
    is "automatic", which is what every existing group already does - so there is no
    obligation to register; column-presence guarded, so re-runnable from the top."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(channel_groups)').fetchall()]
    if 'guide_listings_channel_id' not in existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN guide_listings_channel_id '
                    'INTEGER REFERENCES channels(id)')
    conn.commit()


def _m076_group_default_profile(conn, cur):
    """channel_groups.default_profile_id: the recording profile the record modal pre-selects
    for a group's guide row (dev/changelog/1117). Nullable with no backfill - NULL is "no
    group default", which is what every existing group already has - so there is no
    obligation to register; column-presence guarded, so re-runnable from the top."""
    existing = [r[1] for r in cur.execute('PRAGMA table_info(channel_groups)').fetchall()]
    if 'default_profile_id' not in existing:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN default_profile_id '
                    'INTEGER REFERENCES recording_profiles(id)')
    conn.commit()


def _m077_channel_tests_autoincrement(conn, cur):
    """Rebuild `channel_tests` with AUTOINCREMENT, the same fix migration 55 made for
    `recordings` (dev/changelog/1129).

    A health-score exclusion names a test by id, and SQLite handed a test deleted from the
    top of the table's number to the next test created - so a new check on the same channel
    inherited the old one's exclusion and was silently left out of the score. Deleting an
    on-demand job's results and re-running it is the realistic path, since the freed ids come
    back in the same order. delete_tests_collecting_screenshots() now removes those exclusions
    with their test; this step is the other half, for every consumer of a test id nobody has
    written yet. Both stay, for the reason migration 55's docstring gives.

    The three indexes on the table are carried across by the shared rebuild. Idempotent."""
    _rebuild_with_autoincrement(conn, cur, 'channel_tests')


def _m078_channel_events_autoincrement(conn, cur):
    """Rebuild `channel_events` with AUTOINCREMENT (dev/changelog/1129).

    The failover, stall, placeholder and fast-delivery health-score exclusions name a
    channel event by id. Today those events die only with their whole channel, and that
    path now removes the exclusions too, so no event id can yet be inherited by the wrong
    row. This closes it structurally rather than leaving it resting on where events happen
    to be deleted today, and makes every id a stored reference can point at - recordings,
    tests, events - behave the same way. Idempotent."""
    _rebuild_with_autoincrement(conn, cur, 'channel_events')


def _m079_postcapture_outcome_event_types(conn, cur):
    """Retype the recording events whose outcome was only in their detail text
    (dev/changelog/1140).

    CONCATENATION_DONE was written for a finished join and for every join that gave up;
    CONVERSION_DONE for a finished conversion, a give-up and a user cancel. Each now has its
    own type, and the old rows move to the type they should have had so that every reader
    can trust the type alone - a render shim reading the detail prefix would have kept the
    double meaning in the table for good, and every future reader would need to know it.

    The predicates are what every writer of those rows has put in the detail since the
    first commit: every failure starts `FAILED` (`FAILED: ...`, `FAILED after N
    attempt(s)`), every cancel starts `Conversion cancelled`, and no success starts with
    either. GLOB rather than LIKE because LIKE is case-insensitive. The type names are
    spelled out rather than imported, so this step keeps doing what it did when it shipped.

    Re-runnable from the top: an UPDATE by predicate over rows still carrying the old type
    matches nothing a second time, so it needs no entry in the backfill ledger."""
    retypes = (
        ('CONCATENATION_DONE', 'FAILED*', 'CONCATENATION_FAILED'),
        ('CONVERSION_DONE', 'FAILED*', 'CONVERSION_FAILED'),
        ('CONVERSION_DONE', 'Conversion cancelled*', 'CONVERSION_CANCELLED'),
    )
    for old_type, pattern, new_type in retypes:
        cur.execute('UPDATE recording_events SET event_type = ? '
                    'WHERE event_type = ? AND detail GLOB ?',
                    (new_type, old_type, pattern))
        if cur.rowcount:
            log.info('Retyped %d %s event(s) to %s', cur.rowcount, old_type, new_type)


def _m080_start_deferred(conn, cur):
    """recordings: start_deferred_since / start_deferred_for - when a SCHEDULED recording's
    start began being held, and what it is waiting for (dev/changelog/1141).

    No backfill: NULL means "not being held", which is true of every row that is not
    mid-wait at upgrade time. A row that is mid-wait fills both in at its next retry, at
    most one poll interval after the restart this migration runs in.
    """
    rec_cols = [r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()]
    if 'start_deferred_since' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN start_deferred_since DATETIME')
    if 'start_deferred_for' not in rec_cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN start_deferred_for VARCHAR(500)')
    conn.commit()


def _m082_channel_screenshot_captured_at(conn, cur):
    """channels: screenshot_captured_at - when "Capture screenshot" last saved a frame of
    the channel (dev/changelog/1160).

    No backfill: NULL means "none taken", which is true of every channel before the action
    existed."""
    cols = [r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()]
    if 'screenshot_captured_at' not in cols:
        cur.execute('ALTER TABLE channels ADD COLUMN screenshot_captured_at DATETIME')
    conn.commit()


def _m083_profile_filename_cleanup(conn, cur):
    """recording_profiles: filename_tags_remove / filename_tags_replace - a profile's own
    tag-cleanup lists, saved with its template (dev/changelog/1161).

    The obligation is registered BEFORE the ALTER, so the only crash state is "owed, no
    column yet" (dev/changelog/686). Its discharge needs the global lists from config.yaml
    and runs from create_app(); see _BF_PROFILE_FILENAME_CLEANUP."""
    cols = [r[1] for r in cur.execute('PRAGMA table_info(recording_profiles)').fetchall()]
    if 'filename_tags_remove' not in cols or 'filename_tags_replace' not in cols:
        _register_backfill(conn, cur, _BF_PROFILE_FILENAME_CLEANUP)
    if 'filename_tags_remove' not in cols:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN filename_tags_remove TEXT')
    if 'filename_tags_replace' not in cols:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN filename_tags_replace TEXT')
    conn.commit()


def _m084_account_hosts(conn, cur):
    """account_hosts: the host names a reseller handed out for one account, one of them
    active, listed by the user (app/account_links.py).

    No backfill and no obligation to register (dev/changelog/686): nothing seeds the list
    from existing rows, because an empty list means "leave the URLs as the provider sent
    them", which is exactly what every account did before this table existed. A seeded
    list would be the app writing the user's judgment for them.

    CREATE TABLE/INDEX IF NOT EXISTS throughout, so this step is re-runnable from the top."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS account_hosts (
            id                 INTEGER PRIMARY KEY,
            account_id         INTEGER NOT NULL REFERENCES accounts(id),
            host               VARCHAR(255) NOT NULL,
            position           INTEGER NOT NULL DEFAULT 0,
            is_active          BOOLEAN NOT NULL DEFAULT 0,
            activated_at       DATETIME,
            last_resolved_at   DATETIME,
            last_resolve_error VARCHAR(255),
            created_at         DATETIME NOT NULL,
            CONSTRAINT uq_account_hosts_account_host UNIQUE (account_id, host)
        )
    ''')
    conn.commit()


def _m085_logins(conn, cur):
    """logins + account_logins: the username/passwords an account holds beyond its own,
    each with its own seat count (app/account_links.py, app/connection_limits.py).

    No backfill and no obligation to register (dev/changelog/686): nothing seeds a login
    from `Account.username`/`password`, because an account with no login rows means "one
    seat pool, URLs untouched", which is exactly what every account did before these tables
    existed. A seeded row would be the app writing the user's judgment for them.

    CREATE TABLE IF NOT EXISTS throughout, so this step is re-runnable from the top."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS logins (
            id                  INTEGER PRIMARY KEY,
            name                VARCHAR(100) NOT NULL,
            username            VARCHAR(255) NOT NULL,
            password            VARCHAR(255) NOT NULL,
            max_connections     INTEGER,
            last_refused_at     DATETIME,
            last_refused_detail VARCHAR(255),
            created_at          DATETIME NOT NULL,
            updated_at          DATETIME NOT NULL
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS account_logins (
            account_id INTEGER NOT NULL REFERENCES accounts(id),
            login_id   INTEGER NOT NULL REFERENCES logins(id),
            position   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (account_id, login_id)
        )
    ''')
    conn.commit()


def _m086_providers(conn, cur):
    """providers + accounts.provider_id: the user's label for accounts that reach one
    backend (app/account_links.py, dev/changelog/1170).

    No backfill and no obligation to register (dev/changelog/686): nothing puts an account
    on a provider, because the link is the user's call and measured id overlap between
    unrelated backends makes any inference wrong (DESIGN-account-providers.md §2). NULL is
    "on none", which is what every account was before this step.

    CREATE TABLE IF NOT EXISTS and a column check, so this step is re-runnable from the top."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS providers (
            id         INTEGER PRIMARY KEY,
            name       VARCHAR(100) NOT NULL UNIQUE,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    ''')
    cols = [r[1] for r in cur.execute('PRAGMA table_info(accounts)').fetchall()]
    if 'provider_id' not in cols:
        cur.execute('ALTER TABLE accounts ADD COLUMN provider_id INTEGER REFERENCES providers(id)')
    conn.commit()


_M087_CHUNK = 5000


def _m087_channel_provider_stream_id(conn, cur):
    """channels: provider_stream_id - the provider's stream id out of the stream URL, the key
    the duplicate fold uses for accounts on a provider (dev/changelog/1171,
    DESIGN-account-providers.md §7).

    Defined as accounts.url_provider_stream_id(raw_stream_url), the same parse that defines
    url_normalizable, so it calls current code under the rule in this module's docstring.
    Ledger-gated like _m024: the backfill commits in chunks, so an interrupted run leaves the
    column present and partly filled, and the retry has to finish it rather than read the
    column's existence as done. Every value is recomputed from the URL, so a re-run from the
    top is safe. No index: the fold's query decides that."""
    from .accounts import url_provider_stream_id

    cols = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
    added = 'provider_stream_id' not in cols
    if added:
        _register_backfill(conn, cur, _BF_PROVIDER_STREAM_ID)
        cur.execute('ALTER TABLE channels ADD COLUMN provider_stream_id TEXT')
        conn.commit()
    if _backfill_needed(cur, _BF_PROVIDER_STREAM_ID, added):
        # raw_stream_url first and stream_url as the fallback, matching _m024.
        rows = cur.execute('SELECT id, raw_stream_url, stream_url FROM channels').fetchall()
        values = [(url_provider_stream_id(r[1] or r[2] or ''), r[0]) for r in rows]
        for lo in range(0, len(values), _M087_CHUNK):
            cur.executemany('UPDATE channels SET provider_stream_id = ? WHERE id = ?',
                            values[lo:lo + _M087_CHUNK])
            conn.commit()
        log.info('Backfill: %d of %d channels carry a provider stream id',
                 sum(1 for v in values if v[0] is not None), len(rows))
        _finish_backfill(conn, cur, _BF_PROVIDER_STREAM_ID)



def _m088_duplicate_fold(conn, cur):
    """channels: duplicate_cluster_id + is_duplicate_loser replace is_duplicate_stream_url
    (app/duplicate_streams.py, dev/changelog/1172).

    The old flag said "shares a stream URL with another channel"; the fold now keys on the
    provider's stream id for accounts on a provider, and stores which cluster a channel is
    in and whether it is the copy folded away, so a search reads the answer instead of
    ranking every duplicate per query.

    The obligation to compute both columns is registered before the first ALTER and
    discharged by duplicate_streams.backfill_fold() from create_app(): its ranking reads
    config. Until then every channel reads as not a duplicate, which hides nothing.

    Guarded throughout, so the step is re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if not cols:
        return
    if not {'duplicate_cluster_id', 'is_duplicate_loser'} <= cols \
            or 'is_duplicate_stream_url' in cols:
        _register_backfill(conn, cur, _BF_DUPLICATE_FOLD)
    if 'duplicate_cluster_id' not in cols:
        cur.execute('ALTER TABLE channels ADD COLUMN duplicate_cluster_id INTEGER')
    if 'is_duplicate_loser' not in cols:
        cur.execute('ALTER TABLE channels ADD COLUMN is_duplicate_loser '
                    'BOOLEAN NOT NULL DEFAULT 0')
    cur.execute('DROP INDEX IF EXISTS ix_channels_is_duplicate_stream_url')
    if 'is_duplicate_stream_url' in cols:
        cur.execute('ALTER TABLE channels DROP COLUMN is_duplicate_stream_url')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_duplicate_cluster_id '
                'ON channels (duplicate_cluster_id)')
    # "Show duplicates" off now reads is_duplicate_loser, and ix_channels_standing only
    # pays while it covers every column the standing breakdown reads (migration 48,
    # StandingIndexCoverageTests) - so it is rebuilt with the column added. Asked of the
    # index's own SQL rather than assumed, so a re-run does not rebuild it twice.
    standing = cur.execute("SELECT sql FROM sqlite_master WHERE type = 'index' "
                           "AND name = 'ix_channels_standing'").fetchone()
    if standing is None or 'is_duplicate_loser' not in (standing[0] or ''):
        cur.execute('DROP INDEX IF EXISTS ix_channels_standing')
        cur.execute('CREATE INDEX ix_channels_standing ON channels '
                    '(hidden, in_guide, url_normalizable, account_id, health_score, '
                    'is_duplicate_loser)')
    conn.commit()


def _m089_account_stream_host(conn, cur):
    """accounts: stream_host - the host most of the account's stream URLs are on, which the
    Hosts card shows as a row when nothing is listed (dev/changelog/1176).

    Defined as account_links.dominant_host() over the account's stream URLs, the count
    current_host() makes at sync, so it calls current code under the rule in this module's
    docstring. Ledger-gated: the backfill commits per account, and every value is recomputed
    from the URLs, so a re-run from the top is safe."""
    from .account_links import dominant_host

    cols = {r[1] for r in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    if not cols:
        return
    added = 'stream_host' not in cols
    if added:
        _register_backfill(conn, cur, _BF_ACCOUNT_STREAM_HOST)
        cur.execute('ALTER TABLE accounts ADD COLUMN stream_host VARCHAR(255)')
        conn.commit()
    if _backfill_needed(cur, _BF_ACCOUNT_STREAM_HOST, added):
        account_ids = [r[0] for r in cur.execute('SELECT id FROM accounts').fetchall()]
        for account_id in account_ids:
            host = dominant_host(url for (url,) in cur.execute(
                'SELECT stream_url FROM channels WHERE account_id = ?', (account_id,)).fetchall())
            cur.execute('UPDATE accounts SET stream_host = ? WHERE id = ?', (host, account_id))
            conn.commit()
        log.info('Backfill: stream host stamped on %d accounts', len(account_ids))
        _finish_backfill(conn, cur, _BF_ACCOUNT_STREAM_HOST)


def _m090_recording_rule_id(conn, cur):
    """recordings: rule_id, the auto-record rule that made a recording
    (DESIGN-autoschedule.md §2, dev/changelog/1186).

    No backfill and no obligation to register (dev/changelog/686): no rule existed before
    this column, so NULL - "a person made it" - is the true answer for every existing row.
    The auto_rules and rule_matches tables are new and come from create_all()."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if not cols:
        return
    if 'rule_id' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN rule_id INTEGER REFERENCES auto_rules(id)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_recordings_rule_id ON recordings (rule_id)')
    conn.commit()


def _m091_rule_match_rec_name(conn, cur):
    """rule_matches: rec_name, the name an auto-record rule last gave the recording it made
    (DESIGN-autoschedule.md §5, dev/changelog/1188).

    No backfill and no obligation to register (dev/changelog/686): NULL means "not known to
    be the rule's", and retrack never renames a recording whose row carries NULL - the
    conservative answer for a row written before the column, whose name may have been
    changed by its user since."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(rule_matches)').fetchall()}
    if not cols:
        return
    if 'rec_name' not in cols:
        cur.execute('ALTER TABLE rule_matches ADD COLUMN rec_name VARCHAR(255)')
    conn.commit()


def _m092_auto_rule_last_problems(conn, cur):
    """auto_rules: last_problems, the showings a check that ran could not schedule, split out
    of last_error so that column only ever means "the rule could not run"
    (DESIGN-autoschedule.md §2, dev/changelog/1189).

    No backfill and no obligation to register (dev/changelog/686): a last_error written before
    the split may hold either meaning, and the rule's next check - at most an hour away -
    rewrites both columns. Guessing which meaning an old sentence had would be inferring a
    fact rather than recording one."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(auto_rules)').fetchall()}
    if not cols:
        return
    if 'last_problems' not in cols:
        cur.execute('ALTER TABLE auto_rules ADD COLUMN last_problems TEXT')
    conn.commit()


def _m093_recording_converted_gap_seconds(conn, cur):
    """recordings: converted_gap_seconds, the video a conversion lost that its source still
    had, measured on the output before the source may be deleted (dev/changelog/1200).

    No backfill: NULL means "not checked", which is the truth for every conversion that ran
    before the check existed, and a finished file whose source is already gone has nothing
    to compare against."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if not cols:
        return
    if 'converted_gap_seconds' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN converted_gap_seconds FLOAT')
    conn.commit()


def _m094_sync_log_category_changes(conn, cur):
    """account_sync_logs: categories_added / categories_removed, the provider categories a
    sync found new or gone since the sync before it (dev/changelog/1211).

    No backfill: a past sync's category diff cannot be reconstructed, because the upsert
    overwrites a moved channel's category_name. NULL means "not tracked", never "nothing
    changed"."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(account_sync_logs)').fetchall()}
    if not cols:
        return
    for col in ('categories_added', 'categories_removed'):
        if col not in cols:
            cur.execute(f'ALTER TABLE account_sync_logs ADD COLUMN {col} TEXT')
    conn.commit()


def _m099_is_example(conn, cur):
    """accounts.is_example + channel_groups.is_example, the rows "Try it with example
    channels" created and Delete the examples deletes (app/examples.py, dev/changelog/1281).

    No backfill: nothing created before this existed is an example, so 0 is the true value
    for every existing row, and the server default writes it."""
    for table in ('accounts', 'channel_groups'):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if cols and 'is_example' not in cols:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN is_example BOOLEAN NOT NULL '
                        'DEFAULT 0')
    conn.commit()


def _m100_rename_system_check(conn, cur):
    """The automatic group and its job, "TV Guide Channels", become "TV Guide health check"
    (dev/changelog/1289): two first-time users read the old name as the TV Guide menu and as
    a group of identical feeds. Only rows still carrying the old name move - the group's
    rename route does not refuse the system group, so a name someone chose stays theirs.

    Both names are spelled out rather than imported, so this step keeps doing what it did
    when it shipped. Re-runnable from the top: an UPDATE by predicate over rows still
    carrying the old name matches nothing a second time."""
    for table in ('channel_groups', 'on_demand_test_jobs'):
        if not _has_column(cur, table, 'is_system'):
            continue  # channel_groups lost it in step 199 (dev/changelog/2259)
        cur.execute(f'UPDATE {table} SET name = ? WHERE is_system = 1 AND name = ?',
                    ('TV Guide health check', 'TV Guide Channels'))
        if cur.rowcount:
            log.info('Renamed the system %s row to "TV Guide health check"', table)


def _m101_alert_cleared_by_app(conn, cur):
    """alerts.cleared_by_app - the app took this alert down because what it described is
    over, as opposed to a person dismissing it (dev/changelog/1293). The Alerts page lists
    the last day of these under "Cleared recently".

    No backfill: which earlier dismissals were the app's was never recorded, and guessing
    from the alert type would call a deleted recording's alerts "cleared". 0 is the honest
    value for them, and they only ever count for a day."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(alerts)').fetchall()}
    if cols and 'cleared_by_app' not in cols:
        cur.execute('ALTER TABLE alerts ADD COLUMN cleared_by_app BOOLEAN NOT NULL DEFAULT 0')
    conn.commit()


def _m102_epg_source_indexes(conn, cur):
    """Two indexes the EPG sources review measured as missing (dev/changelog/1298).

    ix_channels_epg_source: `refresh_source_counts()` counts channels per source on
    `epg_source_id` at the end of every import and re-resolve, `foreign_readers()` groups on
    it for every account page, and the deletes collect affected channels on it - each a
    scan of every channel (135 ms warm, 3.0 s cold on 201,057 channels). ix_epg_alt_channel:
    the Channel cascade on an account delete, the hide purge and the channel bulk delete
    read epg_alternate_entries by channel alone, which the (source_id, channel_id) index
    cannot serve - one scan per channel, 11.6 ms each at 200,000 rows. The write costs
    measured for both are on the model definitions. CREATE INDEX IF NOT EXISTS, so the step
    is re-runnable from the top."""
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_epg_source_id '
                'ON channels (epg_source_id)')
    if _has_column(cur, 'epg_alternate_entries', 'channel_id'):
        cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_alt_channel '
                    'ON epg_alternate_entries (channel_id)')
    conn.commit()


def _m103_segment_reconnects(conn, cur):
    """recording_segments: reconnect_count + reconnects_truncated - how many times ffmpeg
    dropped and reopened its connection inside the segment, counted off the whole stderr
    spool when the segment closes (dev/changelog/1306).

    No backfill: the count lived in the segment's DIAGNOSTICS detail string as prose, and a
    segment closed before this column existed stays NULL - "not recorded", which is the
    truth, where a 0 would claim it never reconnected."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recording_segments)').fetchall()}
    if not cols:
        return
    if 'reconnect_count' not in cols:
        cur.execute('ALTER TABLE recording_segments ADD COLUMN reconnect_count INTEGER')
    if 'reconnects_truncated' not in cols:
        cur.execute('ALTER TABLE recording_segments ADD COLUMN reconnects_truncated BOOLEAN')
    conn.commit()


_BF_FORMAT_SURVEY_VERDICT = 'm104.format_survey_verdict'


def _m104_format_survey_verdict(conn, cur):
    """recordings: format_survey_main, format_survey_first, format_survey_other_seconds -
    the whole-file format survey's verdict, for the Recordings list, which cannot read a
    survey event per row (dev/changelog/1307).

    Backfilled from each recording's newest `format_survey` DIAGNOSTICS event, whose
    extra_data holds the survey's stretches: the same `file_format_stretches` the
    postprocessor applies when it writes the columns, so an old row and a new one say the
    same thing. A recording with no such event, or whose survey failed, stays NULL and the
    list keeps reading what its segments opened at. Registered before the ALTER and
    re-runnable from the top (dev/changelog/686)."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if not cols:
        return
    registered = False
    if 'format_survey_main' not in cols:
        _register_backfill(conn, cur, _BF_FORMAT_SURVEY_VERDICT)
        registered = True
        cur.execute('ALTER TABLE recordings ADD COLUMN format_survey_main VARCHAR(32)')
    if 'format_survey_first' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN format_survey_first VARCHAR(32)')
    if 'format_survey_other_seconds' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN format_survey_other_seconds FLOAT')
    conn.commit()
    if _backfill_needed(cur, _BF_FORMAT_SURVEY_VERDICT, registered):
        _backfill_format_survey_verdict(cur)
        conn.commit()
        _finish_backfill(conn, cur, _BF_FORMAT_SURVEY_VERDICT)


def _backfill_format_survey_verdict(cur):
    """Raw SQL over recording_events, newest format_survey event per recording; a recompute
    from the top, so a resumed attempt rewrites every row rather than extending any."""
    import json
    from .channel_groups import file_format_stretches, format_label
    rows = cur.execute(
        "SELECT recording_id, extra_data FROM recording_events "
        "WHERE event_type = 'DIAGNOSTICS' AND extra_data LIKE '%\"format_survey\"%' "
        "ORDER BY recording_id ASC, id DESC").fetchall()
    seen = set()
    for recording_id, raw in rows:
        if recording_id in seen:
            continue
        try:
            extra = json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            continue
        if not isinstance(extra, dict) or extra.get('kind') != 'format_survey':
            continue
        seen.add(recording_id)
        if extra.get('survey_failed'):
            continue
        stretches = file_format_stretches({k: v for k, v in extra.items() if k != 'kind'})
        if not stretches:
            continue
        cur.execute(
            'UPDATE recordings SET format_survey_main = ?, format_survey_first = ?, '
            'format_survey_other_seconds = ? WHERE id = ?',
            (format_label(stretches['main']), format_label(stretches['first']),
             float(sum(s for _k, s, _spans in stretches['others'])), recording_id))


def _m105_segment_settled_probe(conn, cur):
    """recording_segments: probe_settled_resolution, probe_settled_fps, probe_settled_at -
    a second reading of the pin segment's format off its tail, taken by the watchdog once
    the segment has run a while (dev/changelog/1308).

    No backfill: NULL means "not re-read", which is true of every segment captured before
    the watchdog did this."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recording_segments)').fetchall()}
    if not cols:
        return
    if 'probe_settled_resolution' not in cols:
        cur.execute('ALTER TABLE recording_segments ADD COLUMN probe_settled_resolution VARCHAR(32)')
    if 'probe_settled_fps' not in cols:
        cur.execute('ALTER TABLE recording_segments ADD COLUMN probe_settled_fps FLOAT')
    if 'probe_settled_at' not in cols:
        cur.execute('ALTER TABLE recording_segments ADD COLUMN probe_settled_at DATETIME')
    conn.commit()


def _m110_recording_gave_up_reason(conn, cur):
    """recordings: gave_up_reason, one of GAVE_UP_REASONS (dev/changelog/1404).

    No backfill: every give-up before this column left a FAILED row carrying the same reason
    in failure_reason, and that row is still what happened to it."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if cols and 'gave_up_reason' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN gave_up_reason VARCHAR(64)')
    conn.commit()


def _m111_recording_track_end_gap(conn, cur):
    """recordings: track_end_gap_seconds, how far apart the picture and sound end
    (dev/changelog/1424).

    No backfill: measuring a finished recording means waking its file, which nothing may do
    but a user's click. NULL is "not measured"."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if cols and 'track_end_gap_seconds' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN track_end_gap_seconds FLOAT')
    conn.commit()


def _m113_epg_live_new_marks(conn, cur):
    """epg_entries + epg_alternate_entries: is_live and is_new, what the source's XMLTV
    marked with <live/> and <new/> (dev/changelog/1454).

    No backfill: the files are not kept, so a listing imported before this carries NULL
    until its source's next refresh rewrites it. Adding a nullable column rewrites no row
    (0.8 s on 1.6M listings, measured on a copy of the production database)."""
    for table in ('epg_entries', 'epg_alternate_entries'):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if not cols:
            continue
        for col in ('is_live', 'is_new'):
            if col not in cols:
                cur.execute(f'ALTER TABLE {table} ADD COLUMN {col} BOOLEAN')
    conn.commit()


_POSITION_NO_DEFAULT = re.compile(r'(\bposition"?\s+INTEGER)\s+NOT NULL(?!\s+DEFAULT)')


def _m114_position_defaults(conn, cur):
    """account_hosts + account_logins: `position` carries DEFAULT 0, as a fresh build does.

    dev/changelog/1246 put the server default on both models and corrected the CREATE TABLE
    text of migrations 84 and 85, which only a database crossing those steps afterward
    reads. Every install that crossed them earlier kept `position INTEGER NOT NULL`. The
    ORM always supplies the value; the writer that would not is a raw INSERT that omits the
    column, which is what a future migration step is - and MigrationInsertVintageTests
    checks such an INSERT against the model, which has the default, so it would pass the
    suite and abort the upgrade on every real install.

    Derived from the stored DDL so every other character is kept (dev/changelog/937), and
    idempotent: a table whose column already carries a DEFAULT is left alone, so a fresh
    build and a database this already ran on are no-ops, and a run interrupted between the
    two tables finishes the second."""
    for table in ('account_hosts', 'account_logins'):
        row = cur.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if row is None or not _POSITION_NO_DEFAULT.search(row[0]):
            continue
        tmp_name = f'{table}_default_new'
        new_sql = re.sub(rf'^CREATE TABLE "?{table}"? \(', f'CREATE TABLE {tmp_name} (',
                         row[0], count=1)
        if new_sql == row[0]:
            raise RuntimeError(f'Cannot rebuild {table}: its stored CREATE TABLE does not '
                               f'carry the expected header. Stored DDL:\n{row[0]}')
        new_sql = _POSITION_NO_DEFAULT.sub(r'\1 DEFAULT 0 NOT NULL', new_sql, count=1)
        copied, carried = _rebuild_table(conn, cur, table, new_sql, tmp_name)
        conn.commit()
        log.warning('Migration 114: rebuilt %s so its stored DEFAULT for position is 0, as a '
                    'fresh build has (%d row(s), %d index(es) carried over)', table, copied,
                    carried)


def _m112_sports_schedule(conn, cur):
    """The local schedule from TheSportsDB (app/sports_data.py, dev/docs/DESIGN-sports-data.md 9).
    Additive: nothing here is read until someone follows a league."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS sports_leagues (
            id INTEGER NOT NULL PRIMARY KEY,
            tsdb_id INTEGER NOT NULL UNIQUE,
            name VARCHAR(255) NOT NULL,
            sport VARCHAR(64),
            current_season VARCHAR(32),
            match_terms TEXT NOT NULL DEFAULT '[]',
            created_at DATETIME
        );
        CREATE TABLE IF NOT EXISTS sports_follows (
            id INTEGER NOT NULL PRIMARY KEY,
            league_id INTEGER NOT NULL REFERENCES sports_leagues (id),
            team_tsdb_id INTEGER NOT NULL DEFAULT 0,
            rule_id INTEGER NOT NULL DEFAULT 0,
            created_at DATETIME,
            CONSTRAINT uq_sports_follow UNIQUE (league_id, team_tsdb_id, rule_id)
        );
        CREATE TABLE IF NOT EXISTS sports_teams (
            id INTEGER NOT NULL PRIMARY KEY,
            tsdb_id INTEGER NOT NULL UNIQUE,
            full_name VARCHAR(255) NOT NULL,
            names TEXT NOT NULL DEFAULT '[]',
            city VARCHAR(255),
            last_looked_up DATETIME
        );
        CREATE TABLE IF NOT EXISTS sports_fetches (
            id INTEGER NOT NULL PRIMARY KEY,
            target VARCHAR(64) NOT NULL UNIQUE,
            kind VARCHAR(16) NOT NULL,
            league_id INTEGER NOT NULL REFERENCES sports_leagues (id),
            next_due_at DATETIME,
            last_at DATETIME,
            outcome VARCHAR(16),
            reason TEXT,
            row_count INTEGER,
            prev_row_count INTEGER,
            dropped_count INTEGER NOT NULL DEFAULT 0,
            failing_since DATETIME
        );
        CREATE INDEX IF NOT EXISTS ix_sports_fetches_league_id ON sports_fetches (league_id);
        CREATE INDEX IF NOT EXISTS ix_sports_fetches_next_due_at ON sports_fetches (next_due_at);
        CREATE TABLE IF NOT EXISTS sports_state (
            id INTEGER NOT NULL PRIMARY KEY,
            next_call_at DATETIME,
            last_call_at DATETIME,
            backoff_seconds INTEGER NOT NULL DEFAULT 0,
            clean_calls INTEGER NOT NULL DEFAULT 0,
            daily_offset_seconds INTEGER NOT NULL DEFAULT 0,
            last_pruned_at DATETIME
        );
        CREATE TABLE IF NOT EXISTS sports_events (
            id INTEGER NOT NULL PRIMARY KEY,
            tsdb_id INTEGER NOT NULL UNIQUE,
            league_id INTEGER NOT NULL REFERENCES sports_leagues (id),
            season VARCHAR(32),
            round INTEGER,
            name VARCHAR(255) NOT NULL,
            home_team_id INTEGER NOT NULL DEFAULT 0,
            away_team_id INTEGER NOT NULL DEFAULT 0,
            home_name VARCHAR(255),
            away_name VARCHAR(255),
            venue VARCHAR(255),
            city VARCHAR(255),
            start_at DATETIME,
            local_date DATE,
            status VARCHAR(16),
            postponed BOOLEAN NOT NULL DEFAULT 0,
            poster_url TEXT,
            thumb_url TEXT,
            first_seen DATETIME,
            last_seen DATETIME,
            missing_since DATETIME,
            previous_start DATETIME,
            start_changed_at DATETIME
        );
        CREATE INDEX IF NOT EXISTS ix_sports_events_league_start
            ON sports_events (league_id, start_at);
    """)
    conn.commit()


def _m115_sports_matches(conn, cur):
    """The matcher's tables and columns (app/sports_match.py, dev/docs/DESIGN-sports-data.md 6, 7, 9).

    No backfill and no obligation to register (dev/changelog/686): nothing has been matched before
    this, and the matcher's first run fills everything from the tables already there. IF NOT EXISTS
    and a column check throughout, so this step is re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS sports_league_categories (
            id INTEGER NOT NULL PRIMARY KEY,
            league_id INTEGER NOT NULL REFERENCES sports_leagues (id),
            category_name VARCHAR(255) NOT NULL,
            is_replay BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME,
            CONSTRAINT uq_sports_league_category UNIQUE (league_id, category_name)
        );
        CREATE TABLE IF NOT EXISTS sports_matches (
            id INTEGER NOT NULL PRIMARY KEY,
            event_id INTEGER NOT NULL REFERENCES sports_events (id),
            provider_channel_id INTEGER NOT NULL,
            kind VARCHAR(16) NOT NULL,
            program_start_time DATETIME,
            program_stop_time DATETIME,
            title_key VARCHAR(512),
            episode_key VARCHAR(512) NOT NULL DEFAULT '',
            program_title VARCHAR(512),
            program_sub_title VARCHAR(512),
            strength VARCHAR(8) NOT NULL,
            airing VARCHAR(8) NOT NULL,
            reason TEXT NOT NULL,
            first_seen DATETIME,
            last_seen DATETIME,
            gone_since DATETIME,
            rejected_at DATETIME
        );
    """)
    # The table names a provider channel since migration 183, which builds its indexes; these
    # exist only on a database still in the older shape.
    if _has_column(cur, 'sports_matches', 'channel_id'):
        cur.executescript("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_sports_matches_guide
                ON sports_matches (event_id, channel_id, program_start_time, title_key) WHERE kind = 'guide';
            CREATE UNIQUE INDEX IF NOT EXISTS uq_sports_matches_channel
                ON sports_matches (event_id, channel_id) WHERE kind = 'channel_name';
            CREATE INDEX IF NOT EXISTS ix_sports_matches_channel ON sports_matches (channel_id);
        """)
    for table, column, decl in (('sports_leagues', 'trust_sample', 'INTEGER'),
                                ('sports_leagues', 'trust_agreed', 'INTEGER'),
                                ('sports_leagues', 'trust_measured_at', 'DATETIME'),
                                ('sports_events', 'guide_start', 'DATETIME'),
                                ('sports_events', 'guide_channels', 'INTEGER'),
                                ('sports_state', 'last_match_at', 'DATETIME'),
                                ('sports_state', 'match_note', 'TEXT')):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if cols and column not in cols:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
    conn.commit()


def _m116_recording_sports(conn, cur):
    """A recording's TheSportsDB event (app/sports_data.py::link_recording, dev/changelog/1464).

    No backfill and no obligation to register (dev/changelog/686): a recording is linked when it is
    created, after a matcher run while it is unfinished, and when it completes, and the table starts
    empty. IF NOT EXISTS, so re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS recording_sports (
            recording_id INTEGER NOT NULL PRIMARY KEY,
            tsdb_event_id INTEGER NOT NULL,
            league_name VARCHAR(255) NOT NULL,
            event_name VARCHAR(255) NOT NULL,
            home_name VARCHAR(255),
            away_name VARCHAR(255),
            season VARCHAR(32),
            round INTEGER,
            venue VARCHAR(255),
            city VARCHAR(255),
            event_start DATETIME,
            local_date DATE,
            strength VARCHAR(8) NOT NULL,
            airing VARCHAR(8) NOT NULL,
            reason TEXT NOT NULL,
            linked_at DATETIME,
            updated_at DATETIME,
            removed_at DATETIME
        );
    """)
    conn.commit()


def _m117_sports_images(conn, cur):
    """TheSportsDB's poster and thumb for a recording's event (app/sports_images.py,
    dev/changelog/1465): the two addresses on recording_sports, and the downloads by address.

    No backfill and no obligation to register (dev/changelog/686): a link takes its addresses the
    next time it is brought up to date, and the worker downloads what an unfinished recording names.
    Every step checks before it acts, so re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS sports_images (
            id INTEGER NOT NULL PRIMARY KEY,
            url TEXT NOT NULL UNIQUE,
            file_name VARCHAR(64),
            fetched_at DATETIME,
            tried_at DATETIME,
            tries INTEGER NOT NULL DEFAULT 0,
            next_try_at DATETIME,
            reason TEXT
        );
    """)
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recording_sports)').fetchall()}
    for column in ('poster_url', 'thumb_url'):
        if cols and column not in cols:
            cur.execute(f'ALTER TABLE recording_sports ADD COLUMN {column} TEXT')
    conn.commit()


# Every NOT NULL sports column migrations 112, 115 and 117 give a DEFAULT in their (dead) CREATE
# TABLE text, with the literal the model declares as its server_default. Hand-written so the step stays frozen;
# tests/test_migration_parity.py holds it equal to the models, so a sports column gaining a
# server_default lands here or the suite says so.
_SPORTS_DEFAULTS = (
    ('sports_leagues', 'match_terms', "'[]'"),
    ('sports_league_categories', 'is_replay', '0'),
    ('sports_follows', 'team_tsdb_id', '0'),
    ('sports_follows', 'rule_id', '0'),
    ('sports_teams', 'names', "'[]'"),
    ('sports_fetches', 'dropped_count', '0'),
    ('sports_state', 'backoff_seconds', '0'),
    ('sports_state', 'clean_calls', '0'),
    ('sports_state', 'daily_offset_seconds', '0'),
    ('sports_events', 'home_team_id', '0'),
    ('sports_events', 'away_team_id', '0'),
    ('sports_events', 'postponed', '0'),
    ('sports_matches', 'episode_key', "''"),
    ('sports_images', 'tries', '0'),
)


def _m119_rule_sports(conn, cur):
    """auto_rules: what a rule is about from Sports Schedules, and its two options
    (DESIGN-sports-data.md 10, dev/changelog/1490).

    No backfill: every existing rule names nothing, which is what NULL and 0 mean. Each column is
    added only when missing, so re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(auto_rules)').fetchall()}
    for column, decl in (('sports_league_id', 'INTEGER'),
                         ('sports_team_tsdb_id', 'INTEGER'),
                         ('sports_skip_replays', 'BOOLEAN NOT NULL DEFAULT 0'),
                         ('sports_event_channels', 'BOOLEAN NOT NULL DEFAULT 0')):
        if cols and column not in cols:
            cur.execute(f'ALTER TABLE auto_rules ADD COLUMN {column} {decl}')
    conn.commit()


def _m121_sports_name_template(conn, cur):
    """recordings.sports_name_template: a template-made name waiting for its TheSportsDB fields
    (dev/changelog/1498). No backfill: before this no name had such a field. Re-runnable."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if cols and 'sports_name_template' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN sports_name_template TEXT')
    conn.commit()


def _m122_prefer_sports_poster(conn, cur):
    """recording_profiles.prefer_sports_poster (dev/changelog/1505). No backfill: every existing
    profile keeps its pinned poster first, which is what 0 means. Re-runnable."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recording_profiles)').fetchall()}
    # 123 renames it to prefer_sports_art; a database already there must not get it back.
    if cols and 'prefer_sports_poster' not in cols and 'prefer_sports_art' not in cols:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN prefer_sports_poster '
                    'BOOLEAN NOT NULL DEFAULT 0')
    conn.commit()


def _m123_profile_background(conn, cur):
    """recording_profiles: a pinned background (background_file/_width/_height), and
    prefer_sports_poster renamed prefer_sports_art now that it orders both images
    (dev/changelog/1508). RENAME COLUMN keeps every profile's answer. Re-runnable."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recording_profiles)').fetchall()}
    if not cols:
        conn.commit()
        return
    if 'prefer_sports_poster' in cols and 'prefer_sports_art' not in cols:
        cur.execute('ALTER TABLE recording_profiles RENAME COLUMN prefer_sports_poster TO prefer_sports_art')
    elif 'prefer_sports_art' not in cols:
        cur.execute('ALTER TABLE recording_profiles ADD COLUMN prefer_sports_art '
                    'BOOLEAN NOT NULL DEFAULT 0')
    for col, kind in (('background_file', 'VARCHAR(255)'), ('background_width', 'INTEGER'),
                      ('background_height', 'INTEGER')):
        if col not in cols:
            cur.execute(f'ALTER TABLE recording_profiles ADD COLUMN {col} {kind}')
    conn.commit()


def _m124_sports_feed_channels(conn, cur):
    """ChannelBin's own sports channels on the output feed (app/sports_feed.py, dev/changelog/1517,
    1518): the channels themselves, a league's switch and each event's numbered channel. No
    backfill: no sports channel exists before this, and an event is placed the first time its
    league's switch is on. AUTOINCREMENT because a channel's id is its feed id, which an IPTV player
    caches, so a deleted row's id must never be issued again. Re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS sports_feed_channels (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            league_id INTEGER NOT NULL REFERENCES sports_leagues (id),
            team_tsdb_id INTEGER NOT NULL DEFAULT 0,
            number INTEGER NOT NULL DEFAULT 0,
            enabled BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME,
            CONSTRAINT uq_sports_feed_channel UNIQUE (league_id, team_tsdb_id, number)
        );
    """)
    for table, column, decl in (('sports_leagues', 'feed_league_channels', 'BOOLEAN NOT NULL DEFAULT 0'),
                                ('sports_events', 'feed_number', 'INTEGER')):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if cols and column not in cols:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
    conn.commit()


def _m125_output_feed_page(conn, cur):
    """The IPTV output's own switch and its play log (app/output_feed.py, dev/changelog/1525):
    `on_output` on channels and groups, on for every row because nothing was ever off the
    output before this, and the output_feed_plays table. No backfill: the plays before this
    were held in memory and are gone with the process that held them. Re-runnable from the
    top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS output_feed_plays (
            id INTEGER NOT NULL PRIMARY KEY,
            kind VARCHAR(16) NOT NULL,
            at DATETIME NOT NULL,
            first_at DATETIME NOT NULL,
            feed_id INTEGER NOT NULL,
            label VARCHAR(255) NOT NULL DEFAULT '',
            client VARCHAR(64) NOT NULL DEFAULT '',
            channel_id INTEGER,
            channel_name VARCHAR(255),
            account_id INTEGER,
            reason VARCHAR(32),
            message TEXT NOT NULL DEFAULT '',
            seconds INTEGER NOT NULL DEFAULT 0,
            bytes_sent INTEGER NOT NULL DEFAULT 0,
            moves INTEGER NOT NULL DEFAULT 0,
            count INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS ix_output_feed_plays_at ON output_feed_plays (at);
    """)
    for table in ('channels', 'channel_groups'):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if cols and 'on_output' not in cols:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN on_output BOOLEAN NOT NULL DEFAULT 1')
    conn.commit()


def _m126_sports_live_now(conn, cur):
    """sports_events.live_now_at and live_now_until: Go live now, a person opening a game early on
    every sports channel carrying it (app/sports_feed.py, dev/changelog/1530). No backfill: nobody
    has pressed it before this. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_events)').fetchall()}
    for column in ('live_now_at', 'live_now_until'):
        if cols and column not in cols:
            cur.execute(f'ALTER TABLE sports_events ADD COLUMN {column} DATETIME')
    conn.commit()


def _m129_sports_feed_moved(conn, cur):
    """sports_events.feed_moved_at, feed_moved_from and feed_moved_by: the record of a league game
    placed again after a collision on its numbered channel, which the league page shows
    (app/sports_feed.py::place_league_events, dev/changelog/1587). No backfill: a move made before
    this was written to the log only and cannot be told from a first placement. Re-runnable from
    the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_events)').fetchall()}
    for column, kind in (('feed_moved_at', 'DATETIME'), ('feed_moved_from', 'INTEGER'),
                         ('feed_moved_by', 'INTEGER')):
        if cols and column not in cols:
            cur.execute(f'ALTER TABLE sports_events ADD COLUMN {column} {kind}')
    conn.commit()


def _m130_move_when_account_full(conn, cur):
    """recording_profiles.move_when_account_full and recordings.move_when_account_full: the
    profile and per-recording levels of the setting that lets a single-channel recording move
    to another channel with the same program when its account has no connection free
    (app/seat_moves.py, dev/changelog/1611).

    Nullable with no default, for the reason migrations 68 and 69 give: NULL is "use the next
    level up", which every existing profile and recording should do, and a DEFAULT would turn
    that absence into an answer nobody gave. No backfill. Re-runnable from the top."""
    for table in ('recording_profiles', 'recordings'):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if cols and 'move_when_account_full' not in cols:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN move_when_account_full BOOLEAN')
    conn.commit()


def _m131_sports_up_next(conn, cur):
    """sports_up_next_channels: the Up next channels on the output feed (app/sports_up_next.py,
    dev/changelog/1614). No backfill: no Up next channel exists before this, and each is off until a
    person turns it on. AUTOINCREMENT because a league's row id is its feed id, which an IPTV player
    caches. Re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS sports_up_next_channels (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            league_id INTEGER NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME,
            CONSTRAINT uq_sports_up_next_league UNIQUE (league_id)
        );
    """)
    conn.commit()


def _m132_sports_guide_behind(conn, cur):
    """sports_events.guide_behind_start: the start the guide still lists for a game TheSportsDB has
    moved (app/sports_match.py, dev/changelog/1623). No backfill: the next matcher run writes it for
    every game in reach. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_events)').fetchall()}
    if cols and 'guide_behind_start' not in cols:
        cur.execute('ALTER TABLE sports_events ADD COLUMN guide_behind_start DATETIME')
    conn.commit()


def _m133_sports_record_mark(conn, cur):
    """recordings.sports_record_tsdb_id: TheSportsDB's event id when a league page's Record made the
    recording (app/sports_times.py, dev/changelog/1630). No backfill: a recording made before it
    was made without the mark, and nothing can tell now which were. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if cols and 'sports_record_tsdb_id' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN sports_record_tsdb_id INTEGER')
    conn.commit()


def _m134_sports_follow(conn, cur):
    """recordings.sports_window_start/stop (the window ChannelBin gave a Record-made recording) and
    sports_cover_for_id (Cover both's second recording), app/sports_follow.py, dev/changelog/1631.
    No backfill: a Record recording made before this has no window ChannelBin can stand behind as
    its own, so it is left as scheduled. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if cols:
        for name, kind in (('sports_window_start', 'DATETIME'), ('sports_window_stop', 'DATETIME'),
                           ('sports_cover_for_id', 'INTEGER')):
            if name not in cols:
                cur.execute(f'ALTER TABLE recordings ADD COLUMN {name} {kind}')
        cur.execute('CREATE INDEX IF NOT EXISTS ix_recordings_sports_cover_for_id '
                    'ON recordings (sports_cover_for_id)')
    conn.commit()


def _m136_recording_start_from(conn, cur):
    """recordings.sports_start_from: where the start came from for a recording a league page's Record
    made from an event channel's name (app/sports_follow.py, dev/changelog/1660). No backfill: an
    earlier one was saved as a person's window (sports_window_start NULL), which nothing moves, so
    where its start came from changes nothing for it. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if cols and 'sports_start_from' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN sports_start_from VARCHAR(8)')
    conn.commit()


def _m137_account_stream_checks(conn, cur):
    """account_stream_checks: a few of an account's channels test-played to show its stream URLs
    play at all (app/stream_check.py, dev/changelog/1665). No backfill: no check exists before
    this. Re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS account_stream_checks (
            id INTEGER NOT NULL PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES accounts (id),
            "trigger" VARCHAR(16) NOT NULL,
            status VARCHAR(16) NOT NULL,
            verdict VARCHAR(24),
            created_at DATETIME NOT NULL,
            started_at DATETIME,
            finished_at DATETIME,
            retry_at DATETIME,
            wait_reason TEXT,
            tested_count INTEGER NOT NULL DEFAULT 0,
            played_count INTEGER NOT NULL DEFAULT 0,
            constructed BOOLEAN NOT NULL DEFAULT 0,
            results TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_account_stream_checks_account_id
            ON account_stream_checks (account_id);
    """)
    conn.commit()


_MAX_CONNECTIONS_NOT_NULL = re.compile(r'(\bmax_connections"?\s+INTEGER)\s+NOT NULL')


def _m138_playlist_rows(conn, cur):
    """The playlist's own host and login as rows with an on/off switch (dev/changelog/1670):
    account_hosts.enabled + from_playlist, account_logins.enabled, logins.playlist_account_id
    with its unique index, and logins.max_connections made nullable - NULL is a playlist
    login's "the account's own Max connections", which SQLite cannot allow by ALTER, so the
    table is rebuilt from its stored DDL with every other character kept (dev/changelog/937).

    No backfill and no obligation to register (dev/changelog/686): every switch starts on,
    which is what every row meant before the column existed, and the playlist's rows are
    listed by each account's next sync, not here. Re-runnable from the top: every ADD COLUMN
    asks PRAGMA table_info first, the index is IF NOT EXISTS, and a logins table whose
    max_connections already allows NULL is left alone."""
    hosts = {r[1] for r in cur.execute('PRAGMA table_info(account_hosts)').fetchall()}
    if hosts and 'enabled' not in hosts:
        cur.execute('ALTER TABLE account_hosts ADD COLUMN enabled BOOLEAN NOT NULL DEFAULT 1')
    if hosts and 'from_playlist' not in hosts:
        cur.execute('ALTER TABLE account_hosts ADD COLUMN from_playlist BOOLEAN NOT NULL DEFAULT 0')
    held = {r[1] for r in cur.execute('PRAGMA table_info(account_logins)').fetchall()}
    if held and 'enabled' not in held:
        cur.execute('ALTER TABLE account_logins ADD COLUMN enabled BOOLEAN NOT NULL DEFAULT 1')
    logins = {r[1] for r in cur.execute('PRAGMA table_info(logins)').fetchall()}
    if logins and 'playlist_account_id' not in logins:
        cur.execute('ALTER TABLE logins ADD COLUMN playlist_account_id INTEGER REFERENCES accounts (id)')
    conn.commit()
    row = cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='logins'").fetchone()
    if row is not None and _MAX_CONNECTIONS_NOT_NULL.search(row[0]):
        tmp_name = 'logins_nullable_new'
        new_sql = re.sub(r'^CREATE TABLE "?logins"? \(', f'CREATE TABLE {tmp_name} (', row[0], count=1)
        if new_sql == row[0]:
            raise RuntimeError('Cannot rebuild logins: its stored CREATE TABLE does not carry the '
                               f'expected header. Stored DDL:\n{row[0]}')
        new_sql = _MAX_CONNECTIONS_NOT_NULL.sub(r'\1', new_sql, count=1)
        copied, carried = _rebuild_table(conn, cur, 'logins', new_sql, tmp_name)
        conn.commit()
        log.warning('Migration 138: rebuilt logins so max_connections may be NULL, a playlist '
                    'login\'s "the account\'s own Max connections" (%d row(s), %d index(es) '
                    'carried over)', copied, carried)
    if logins:
        cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_logins_playlist_account '
                    'ON logins (playlist_account_id)')
    conn.commit()


def _m139_switched_at(conn, cur):
    """account_hosts.switched_at and account_logins.switched_at: when the user last moved the
    row's on/off switch, for the row's "Off since" and the account's Activity card
    (dev/changelog/1671). Nullable, no backfill: a switch nobody has moved has no time to show.
    Re-runnable: each ADD COLUMN asks PRAGMA table_info first."""
    for table in ('account_hosts', 'account_logins'):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if cols and 'switched_at' not in cols:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN switched_at DATETIME')
    conn.commit()


def _m140_login_blocks(conn, cur):
    """login_blocks: the stretches of time the user has told ChannelBin to keep off one login
    (app/account_blocks.py, dev/changelog/1672). No backfill and no obligation to register
    (dev/changelog/686): an upgrading database has no login blocks, which is what it meant
    before this table existed. Re-runnable from the top: IF NOT EXISTS throughout."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS login_blocks (
            id INTEGER NOT NULL PRIMARY KEY,
            login_id INTEGER NOT NULL REFERENCES logins (id),
            start_time DATETIME NOT NULL,
            stop_time DATETIME,
            created_at DATETIME NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_login_blocks_login_id ON login_blocks (login_id);
    """)
    conn.commit()


def _m141_host_checks(conn, cur):
    """host_checks: one row per check of a listed host name - lookup, connect and answer times
    and what each found (app/host_checks.py, dev/changelog/1674). No backfill and no
    obligation to register: an upgrading database has no checks yet, which the account page
    reads as "not tested yet". Re-runnable from the top: IF NOT EXISTS throughout."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS host_checks (
            id INTEGER NOT NULL PRIMARY KEY,
            host VARCHAR(255) NOT NULL,
            checked_at DATETIME NOT NULL,
            kind VARCHAR(16) NOT NULL,
            status VARCHAR(16) NOT NULL,
            lookup_ms INTEGER,
            connect_ms INTEGER,
            answer_ms INTEGER,
            http_status INTEGER,
            port INTEGER,
            error VARCHAR(255),
            in_use BOOLEAN NOT NULL DEFAULT 0,
            trigger VARCHAR(16) NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_host_checks_host_checked_at ON host_checks (host, checked_at);
    """)
    conn.commit()


def _m142_output_seconds(conn, cur):
    """Time each account spent streaming to IPTV players (dev/changelog/1676):
    output_feed_plays.account_seconds, a finished play's provider time split by account;
    account_stat_days.output_seconds, its ledger column; account_stat_state.play_watermark,
    how far the fold has read the plays. No backfill and no obligation to register: a play
    written before this has no split, so it can be credited to no account, and the fold
    passes it with nothing. A watermark of 0 is a fold that has read no play yet, which is
    true. Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    for table, column, kind in (
            ('output_feed_plays', 'account_seconds', 'TEXT'),
            ('account_stat_days', 'output_seconds', 'FLOAT NOT NULL DEFAULT 0'),
            ('account_stat_state', 'play_watermark', 'INTEGER NOT NULL DEFAULT 0')):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if cols and column not in cols:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')
    conn.commit()


def _m143_hide_rule_account_counts(conn, cur):
    """channel_hide_rules.account_counts: what each hide rule matches on each account, so the
    Hide Channels page can count a rule on the accounts a person picked (dev/changelog/1678).
    The obligation is registered before the column exists and discharged by
    channel_hiding.backfill_rule_account_counts() from create_app(), which recounts every
    rule. Re-runnable from the top: the ADD COLUMN asks PRAGMA table_info first."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channel_hide_rules)').fetchall()}
    if not cols:
        return
    _register_backfill(conn, cur, _BF_HIDE_RULE_ACCOUNT_COUNTS)
    if 'account_counts' not in cols:
        cur.execute('ALTER TABLE channel_hide_rules ADD COLUMN account_counts TEXT')
    conn.commit()


def _m144_recording_source_channel(conn, cur):
    """recordings.source_channel_id: the channel whose guide listing a recording was made from, so
    a group recording of a game records from the members showing that game (dev/changelog/1690).
    No backfill: a recording scheduled before this has no source, and the recorder treats it as
    it always did. Re-runnable from the top: the ADD COLUMN asks PRAGMA table_info first."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    if cols and 'source_channel_id' not in cols:
        cur.execute('ALTER TABLE recordings ADD COLUMN source_channel_id INTEGER')
    conn.commit()


def _m145_pip_channels(conn, cur):
    """Picture-in-picture channels on the output feed (app/pip_channels.py,
    dev/docs/DESIGN-pip-channels.md 4.1). No backfill: none exists before this. AUTOINCREMENT
    because a channel's id gives its feed id, which an IPTV player caches, so a removed row's id
    must never be issued again. Re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS pip_channels (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(40) NOT NULL,
            main_kind VARCHAR(16),
            main_ref INTEGER,
            main_query VARCHAR(80),
            inset_kind VARCHAR(16),
            inset_ref INTEGER,
            inset_query VARCHAR(80),
            layout VARCHAR(16) NOT NULL DEFAULT 'corner',
            corner VARCHAR(2) NOT NULL DEFAULT 'br',
            size VARCHAR(1) NOT NULL DEFAULT 'm',
            swapped_copy BOOLEAN NOT NULL DEFAULT 0,
            on_output BOOLEAN NOT NULL DEFAULT 1,
            created_at DATETIME,
            updated_at DATETIME
        );
    """)
    conn.commit()


def _m146_epg_scorecard(conn, cur):
    """The EPG source scorecard's stored numbers (app/epg_scorecard.py, dev/changelog/1717): six
    detail counts on each directory row, one row per source refresh, and the agreement of two
    sources per channel. No backfill and no obligation to register: the counts are NULL ("not
    counted") until a source's next import rewrites its directory, a refresh history starts
    with the next refresh, and the agreement job fills its table after the next import.
    Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first, IF NOT EXISTS
    throughout."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(epg_source_channels)').fetchall()}
    if cols:
        for name in ('described', 'subtitled', 'categorized', 'rated', 'flagged', 'doubled'):
            if name not in cols:
                cur.execute(f'ALTER TABLE epg_source_channels ADD COLUMN {name} INTEGER')
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS epg_source_refreshes (
            id INTEGER NOT NULL PRIMARY KEY,
            source_id INTEGER NOT NULL REFERENCES epg_sources (id),
            started_at DATETIME NOT NULL,
            finished_at DATETIME NOT NULL,
            status VARCHAR(16) NOT NULL,
            entries INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_epg_source_refreshes_source
            ON epg_source_refreshes (source_id, finished_at);
        CREATE TABLE IF NOT EXISTS epg_source_agreements (
            id INTEGER NOT NULL PRIMARY KEY,
            provider_channel_id INTEGER NOT NULL,
            source_id INTEGER NOT NULL REFERENCES epg_sources (id),
            other_source_id INTEGER NOT NULL REFERENCES epg_sources (id),
            verdict VARCHAR(16) NOT NULL,
            compared INTEGER NOT NULL,
            paired INTEGER NOT NULL,
            checked_at DATETIME NOT NULL,
            CONSTRAINT uq_epg_source_agreement UNIQUE (provider_channel_id, source_id, other_source_id)
        );
    """)
    conn.commit()


def _m147_epg_findings(conn, cur):
    """The EPG findings (app/epg_scorecard.py, dev/changelog/1718): one table the check
    rewrites per account, and three case-folded lookup indexes that took accepting a name
    match from 75 ms to 14 ms a channel. No backfill: the findings arrive with the check
    after the next import. Re-runnable from the top, IF NOT EXISTS throughout."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS epg_findings (
            id INTEGER NOT NULL PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES accounts (id),
            source_id INTEGER NOT NULL REFERENCES epg_sources (id),
            kind VARCHAR(16) NOT NULL,
            subject VARCHAR(255),
            count INTEGER NOT NULL,
            detail TEXT,
            found_at DATETIME NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_epg_findings_account ON epg_findings (account_id);
        CREATE INDEX IF NOT EXISTS ix_epg_source_channels_lower_id
            ON epg_source_channels (source_id, lower(xml_id), entry_count);
        CREATE INDEX IF NOT EXISTS ix_epg_channel_keys_lower_key
            ON epg_channel_keys (source_id, lower("key"));
        CREATE INDEX IF NOT EXISTS ix_channels_lower_epg_id ON channels (lower(epg_channel_id));
    """)
    conn.commit()


def _m149_epg_channel_stretches(conn, cur):
    """What each later source does for a channel's guide past its first source's end
    (epg_sources.place_stretches(), dev/changelog/1722). No backfill: the rows, and the
    listings they move into the guide, arrive with each source's next import. Re-runnable
    from the top, IF NOT EXISTS throughout."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS epg_channel_stretches (
            id INTEGER NOT NULL PRIMARY KEY,
            provider_channel_id INTEGER NOT NULL,
            source_id INTEGER NOT NULL REFERENCES epg_sources (id),
            position INTEGER NOT NULL,
            after_source_id INTEGER REFERENCES epg_sources (id),
            outcome VARCHAR(20) NOT NULL,
            updated_at DATETIME NOT NULL,
            CONSTRAINT uq_epg_channel_stretch UNIQUE (provider_channel_id, source_id)
        );
        CREATE INDEX IF NOT EXISTS ix_epg_channel_stretches_source
            ON epg_channel_stretches (source_id, outcome);
    """)
    conn.commit()


def _m150_epg_source_expiry(conn, cur):
    """epg_sources.expires_on: the day a paid guide's subscription ends (dev/changelog/1724).
    No backfill: nobody has given one yet. Re-runnable from the top: the ADD COLUMN asks
    PRAGMA table_info first."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(epg_sources)').fetchall()}
    if cols and 'expires_on' not in cols:
        cur.execute('ALTER TABLE epg_sources ADD COLUMN expires_on DATE')
    conn.commit()


def _m151_epg_source_games(conn, cur):
    """epg_source_games: which followed sports games each EPG source would match
    (app/epg_scorecard.py, dev/changelog/1726). No backfill: the rows arrive with the EPG
    check after the next import. Re-runnable from the top, IF NOT EXISTS throughout."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS epg_source_games (
            id INTEGER NOT NULL PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES accounts (id),
            source_id INTEGER NOT NULL REFERENCES epg_sources (id),
            through_day DATE,
            followed INTEGER NOT NULL,
            listed INTEGER NOT NULL,
            listed_later INTEGER NOT NULL,
            live INTEGER NOT NULL,
            channels INTEGER NOT NULL,
            only_here INTEGER NOT NULL,
            event_ids TEXT NOT NULL,
            counted_at DATETIME NOT NULL,
            CONSTRAINT uq_epg_source_games UNIQUE (account_id, source_id)
        );
    """)
    conn.commit()


def _m152_output_feed_logins(conn, cur):
    """output_feed_logins: logins for other users on the IPTV output, and
    output_feed_plays.feed_login, which login a play came in on (dev/changelog/1760). No backfill:
    every play before this came in on the main login, which is what NULL says. Re-runnable from
    the top: IF NOT EXISTS, and the ADD COLUMN asks PRAGMA table_info first."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS output_feed_logins (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(100) NOT NULL DEFAULT '',
            username VARCHAR(60) NOT NULL,
            password VARCHAR(60) NOT NULL,
            enabled BOOLEAN NOT NULL DEFAULT 1,
            max_streams INTEGER NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL,
            UNIQUE (username)
        );
    """)
    cols = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_plays)').fetchall()}
    if cols and 'feed_login' not in cols:
        cur.execute('ALTER TABLE output_feed_plays ADD COLUMN feed_login VARCHAR(60)')
    conn.commit()


def _m153_output_feed_login_lineup(conn, cur):
    """output_feed_logins.lineup: the channels a login for another user gets (dev/changelog/1764).
    No backfill: NULL is every channel the output offers, which keeps every login made before
    step 153 as it was. Re-runnable from the top: the ADD COLUMN asks PRAGMA table_info first."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    if cols and 'lineup' not in cols:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN lineup TEXT')
    conn.commit()


def _m154_output_feed_login_accounts(conn, cur):
    """output_feed_logins.accounts: the IPTV accounts a login for another user plays from, in
    place of the output's own list (dev/changelog/1765). No backfill: NULL is the output's list,
    which keeps every login made before step 154 as it was. Re-runnable from the top: the ADD
    COLUMN asks PRAGMA table_info first."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    if cols and 'accounts' not in cols:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN accounts TEXT')
    conn.commit()


def _m155_login_hosts(conn, cur):
    """login_hosts: the host names of the reseller who sold a login, which a stream seated on
    that login is launched on (DESIGN-account-providers.md §14, dev/changelog/1778).

    No backfill and no obligation to register (dev/changelog/686): an account's hosts stay on
    the account, and a login with no rows here uses them exactly as before. Putting a host on
    a login is always the user's act. CREATE TABLE IF NOT EXISTS, so re-runnable."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS login_hosts (
            id                 INTEGER PRIMARY KEY,
            login_id           INTEGER NOT NULL REFERENCES logins(id),
            host               VARCHAR(255) NOT NULL,
            position           INTEGER NOT NULL DEFAULT 0,
            is_active          BOOLEAN NOT NULL DEFAULT 0,
            activated_at       DATETIME,
            enabled            BOOLEAN NOT NULL DEFAULT 1,
            switched_at        DATETIME,
            last_resolved_at   DATETIME,
            last_resolve_error VARCHAR(255),
            created_at         DATETIME NOT NULL,
            CONSTRAINT uq_login_hosts_login_host UNIQUE (login_id, host)
        )
    ''')
    conn.commit()


def _m156_output_feed_login_switches(conn, cur):
    """output_feed_logins.provider_direct and full_refusals: whether a login's player may be sent
    straight to the IPTV provider at home, and whether its player is told a refusal's whole
    reason there (dev/changelog/1781). Both off for every row: before this step only the main
    login in config.yaml had either, and app/__init__.py::_move_main_output_login moves that one
    in with both on. Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    for col in ('provider_direct', 'full_refusals'):
        if cols and col not in cols:
            cur.execute(f'ALTER TABLE output_feed_logins ADD COLUMN {col} BOOLEAN NOT NULL DEFAULT 0')
    conn.commit()


def _m157_output_feed_login_lineup_except(conn, cur):
    """output_feed_logins.lineup_except: the channels a login does not get, every other channel
    on the output included (dev/changelog/1787). No backfill: NULL is none, which keeps every
    login made before step 157 as it was. Re-runnable from the top: the ADD COLUMN asks PRAGMA
    table_info first."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    if cols and 'lineup_except' not in cols:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN lineup_except TEXT')
    conn.commit()

def _m158_channel_replacements(conn, cur):
    """channel_replacements: a channel that took the place of one its playlist stopped listing,
    and ix_channels_provider_stream_id, the index a replacement's candidates are found by
    (dev/docs/DESIGN-channel-successors.md sections 4 and 5, dev/changelog/1794).

    No backfill and no obligation to register (dev/changelog/686): a replacement is always the
    user's act, so no row exists until one is accepted. IF NOT EXISTS on both, so re-runnable."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS channel_replacements (
            id               INTEGER NOT NULL,
            old_channel_id   INTEGER,
            new_channel_id   INTEGER NOT NULL,
            accepted_at      DATETIME NOT NULL,
            match_kind       VARCHAR(16) NOT NULL,
            health_carried   BOOLEAN NOT NULL,
            carried          TEXT,
            old_name         VARCHAR(512) NOT NULL,
            old_account_name VARCHAR(255),
            PRIMARY KEY (id),
            UNIQUE (old_channel_id),
            FOREIGN KEY(old_channel_id) REFERENCES channels (id),
            FOREIGN KEY(new_channel_id) REFERENCES channels (id)
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channel_replacements_new_channel_id '
                'ON channel_replacements (new_channel_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_provider_stream_id '
                'ON channels (provider_stream_id)')
    conn.commit()


def _m159_output_arrangement(conn, cur):
    """output_categories + output_items: the IPTV output's own categories, with ids that stay
    put, and where each channel sits in them (DESIGN-output-feed.md 16.3, dev/changelog/1797).

    The obligation to fill them from today's order is registered before the tables are made,
    and output_arrangement.backfill() discharges it from create_app() in the commit that fills
    them (dev/changelog/686). CREATE TABLE IF NOT EXISTS, so re-runnable from the top."""
    _register_backfill(conn, cur, _BF_OUTPUT_ARRANGEMENT)
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS output_categories (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            origin VARCHAR(16) NOT NULL,
            builtin VARCHAR(16),
            source_key VARCHAR(255),
            source_name VARCHAR(255),
            name VARCHAR(100),
            position INTEGER NOT NULL DEFAULT 0,
            placed_auto BOOLEAN NOT NULL DEFAULT 0,
            last_sent_at DATETIME,
            created_at DATETIME NOT NULL,
            UNIQUE (source_key)
        );
        CREATE TABLE IF NOT EXISTS output_items (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            item_kind VARCHAR(16) NOT NULL,
            item_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL REFERENCES output_categories (id),
            home_category_id INTEGER NOT NULL REFERENCES output_categories (id),
            position INTEGER NOT NULL DEFAULT 0,
            name VARCHAR(100),
            placed_auto BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL,
            CONSTRAINT uq_output_item UNIQUE (item_kind, item_id)
        );
    """)
    conn.commit()


def _m160_output_login_arrangement(conn, cur):
    """output_feed_logins.category_order, output_login_categories, output_login_items: what one
    IPTV output login has of its own in the arrangement, only where it differs from everyone's
    (DESIGN-output-feed.md 16.6, dev/changelog/1804).

    No backfill and no obligation to register (dev/changelog/686): NULL and no row are "follows
    everyone's", which is what every login had before this step. Re-runnable from the top: the
    ADD COLUMN asks PRAGMA table_info first and the tables are IF NOT EXISTS."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    if cols and 'category_order' not in cols:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN category_order TEXT')
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS output_login_categories (
            id INTEGER NOT NULL PRIMARY KEY,
            login_id INTEGER NOT NULL REFERENCES output_feed_logins (id),
            category_id INTEGER NOT NULL REFERENCES output_categories (id),
            name VARCHAR(100),
            item_order TEXT,
            CONSTRAINT uq_output_login_category UNIQUE (login_id, category_id)
        );
        CREATE TABLE IF NOT EXISTS output_login_items (
            id INTEGER NOT NULL PRIMARY KEY,
            login_id INTEGER NOT NULL REFERENCES output_feed_logins (id),
            item_id INTEGER NOT NULL REFERENCES output_items (id),
            name VARCHAR(100),
            category_id INTEGER REFERENCES output_categories (id),
            CONSTRAINT uq_output_login_item UNIQUE (login_id, item_id)
        );
    """)
    conn.commit()


def _m167_output_dynamic_categories(conn, cur):
    """The four tables of a dynamic category on the IPTV output (DESIGN-output-feed.md 17.2,
    17.3, 17.11, dev/changelog/1869): its settings, the channels its search has matched, and
    its history.

    No backfill and no obligation to register (dev/changelog/686): no dynamic category exists
    before this step. Re-runnable from the top: every statement is IF NOT EXISTS.
    output_dynamic_members is AUTOINCREMENT because its id is a feed id an IPTV player caches."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS output_dynamic_categories (
            id INTEGER NOT NULL PRIMARY KEY,
            category_id INTEGER NOT NULL UNIQUE REFERENCES output_categories (id),
            search_params TEXT NOT NULL,
            bar_alive BOOLEAN NOT NULL DEFAULT 0,
            bar_min_score INTEGER,
            bar_min_height INTEGER,
            sort VARCHAR(16) NOT NULL DEFAULT 'name',
            sort_dir INTEGER NOT NULL DEFAULT 1,
            refreshed_at DATETIME,
            refresh_trigger VARCHAR(16),
            refresh_waiting VARCHAR(255),
            refresh_error VARCHAR(255)
        );
        CREATE TABLE IF NOT EXISTS output_dynamic_members (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER REFERENCES output_categories (id),
            collection_id INTEGER REFERENCES channel_collections (id),
            provider_channel_id INTEGER,
            group_id INTEGER,
            state VARCHAR(16) NOT NULL,
            reason VARCHAR(255),
            state_since DATETIME NOT NULL,
            first_matched_at DATETIME NOT NULL,
            last_matched_at DATETIME,
            left_out_at DATETIME,
            sent BOOLEAN NOT NULL DEFAULT 0,
            added_at DATETIME,
            check_off_at DATETIME,
            CONSTRAINT uq_output_dynamic_member_provider_channel UNIQUE (category_id, provider_channel_id),
            CONSTRAINT uq_output_dynamic_member_group UNIQUE (category_id, group_id),
            CONSTRAINT uq_collection_member_provider_channel UNIQUE (collection_id, provider_channel_id),
            CONSTRAINT uq_collection_member_group UNIQUE (collection_id, group_id)
        );
        CREATE INDEX IF NOT EXISTS ix_output_dynamic_members_provider_channel
            ON output_dynamic_members (provider_channel_id);
        CREATE TABLE IF NOT EXISTS output_category_changes (
            id INTEGER NOT NULL PRIMARY KEY,
            category_id INTEGER REFERENCES output_categories (id),
            collection_id INTEGER REFERENCES channel_collections (id),
            at DATETIME NOT NULL,
            "trigger" VARCHAR(16) NOT NULL,
            trigger_label VARCHAR(255),
            joined INTEGER NOT NULL DEFAULT 0,
            "left" INTEGER NOT NULL DEFAULT 0,
            new_waiting INTEGER NOT NULL DEFAULT 0,
            no_longer_match INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS ix_output_category_changes_collection_at
            ON output_category_changes (collection_id, at);
        CREATE TABLE IF NOT EXISTS output_category_change_rows (
            id INTEGER NOT NULL PRIMARY KEY,
            change_id INTEGER NOT NULL REFERENCES output_category_changes (id),
            channel_id INTEGER,
            group_id INTEGER,
            name VARCHAR(255) NOT NULL,
            kind VARCHAR(16) NOT NULL,
            reason VARCHAR(255)
        );
        CREATE INDEX IF NOT EXISTS ix_output_category_change_rows_change
            ON output_category_change_rows (change_id, kind);
    """)
    if _has_column(cur, 'output_category_changes', 'category_id'):
        # Not on a database built after migration 201, where a history line names a collection.
        cur.execute('CREATE INDEX IF NOT EXISTS ix_output_category_changes_category_at '
                    'ON output_category_changes (category_id, at)')
    conn.commit()


#: Backfill ledger name of step 168's health check for each dynamic category that has none.
_BF_DYNAMIC_CATEGORY_CHECKS = 'on_demand_test_jobs.output_category_id'


def _m168_dynamic_category_checks(conn, cur):
    """on_demand_test_jobs.output_category_id and its unique index: a dynamic IPTV output
    category owns a health check as a channel group does (DESIGN-output-feed.md 17.8,
    dev/changelog/1871).

    Ledger-gated backfill: every dynamic category made before this step gets its check, with
    no schedule (QUEUED, as a new group's is). A category made from here on is given a daily
    one in the maintenance window; switching a nightly check on for a category that already
    exists is its owner's call. Re-runnable from the top: a category that already has a job is
    skipped, and no web UI write can happen before this step finishes."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(on_demand_test_jobs)').fetchall()}
    if not cols:
        return
    if 'output_category_id' not in cols and 'collection_id' in cols:
        # A database built after migration 201 took the column away: a category's check is
        # its channel collection's, and there is nothing of this step's to add.
        return
    added = 'output_category_id' not in cols
    if added:
        _register_backfill(conn, cur, _BF_DYNAMIC_CATEGORY_CHECKS)
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN output_category_id INTEGER '
                    'REFERENCES output_categories (id)')
    cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_on_demand_test_jobs_output_category '
                'ON on_demand_test_jobs (output_category_id)')
    conn.commit()
    if not _backfill_needed(cur, _BF_DYNAMIC_CATEGORY_CHECKS, added):
        return
    if {r[1] for r in cur.execute('PRAGMA table_info(output_dynamic_categories)').fetchall()}:
        # Frozen literals: OD_JOB_STATUS_QUEUED, and the name a category's check is made with.
        rows = cur.execute("""
            SELECT c.id, COALESCE(c.name, c.source_name, 'Category')
            FROM output_dynamic_categories d JOIN output_categories c ON c.id = d.category_id
            WHERE c.id NOT IN (SELECT output_category_id FROM on_demand_test_jobs
                               WHERE output_category_id IS NOT NULL)""").fetchall()
        for cat_id, name in rows:
            cur.execute(
                'INSERT INTO on_demand_test_jobs (name, is_system, status, created_at, recurring, '
                'recur_paused, recur_use_window, output_category_id) VALUES (?, 0, ?, ?, 0, 0, 0, ?)',
                (f'{name} - health check'[:512], 'QUEUED', _utc_stamp(), cat_id))
        conn.commit()
    _finish_backfill(conn, cur, _BF_DYNAMIC_CATEGORY_CHECKS)


def _m161_sports_channel_check(conn, cur):
    """sports_events.channel_check_at and channel_check: the last check of a game's channels and
    what it found (app/game_check.py, dev/changelog/1806). No backfill and no obligation to
    register (dev/changelog/686): NULL is "never checked", true of every game before this step.
    Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_events)').fetchall()}
    for column, kind in (('channel_check_at', 'DATETIME'), ('channel_check', 'TEXT')):
        if cols and column not in cols:
            cur.execute(f'ALTER TABLE sports_events ADD COLUMN {column} {kind}')
    conn.commit()


def _m169_observation_scope(conn, cur):
    """channel_tests.scope, channels.stream_observed and health_rescore_pending: whose fact a
    health observation is, and the rows a cluster change owes a replay
    (dev/docs/DESIGN-provider-streams.md sections 4 and 5, dev/changelog/1883). No backfill
    and no obligation to register (dev/changelog/686): an observation stored before this step
    has no scope and stays its own row's, by design (section 5.4), so NULL and 0 are true of
    every row. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channel_tests)').fetchall()}
    if cols and 'scope' not in cols:
        cur.execute('ALTER TABLE channel_tests ADD COLUMN scope VARCHAR(16)')
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if cols and 'stream_observed' not in cols:
        cur.execute('ALTER TABLE channels ADD COLUMN stream_observed BOOLEAN NOT NULL DEFAULT 0')
    if cols:
        cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_stream_observed '
                    'ON channels (id) WHERE stream_observed')
    cur.execute('CREATE TABLE IF NOT EXISTS health_rescore_pending ('
                'channel_id INTEGER NOT NULL PRIMARY KEY, queued_at DATETIME NOT NULL)')
    conn.commit()


def _m170_test_confirms(conn, cur):
    """channel_tests.confirms_test_id: the earlier test a health check's second test, on
    another account's copy of the stream, was run to settle
    (dev/docs/DESIGN-provider-streams.md 4.3, dev/changelog/1884). No backfill and no
    obligation to register (dev/changelog/686): NULL is "not a confirming test", true of
    every test before this step. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channel_tests)').fetchall()}
    if cols and 'confirms_test_id' not in cols:
        cur.execute('ALTER TABLE channel_tests ADD COLUMN confirms_test_id INTEGER')
    conn.commit()


def _m171_test_game_check(conn, cur):
    """channel_tests.game_check_event_id: the game whose health check ran a test
    (app/game_check.py, dev/changelog/1888). No backfill and no obligation to register
    (dev/changelog/686): NULL is "not a game's check", and a game's tests from before this step
    stored nothing that could say which game they were for. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channel_tests)').fetchall()}
    if cols and 'game_check_event_id' not in cols:
        cur.execute('ALTER TABLE channel_tests ADD COLUMN game_check_event_id INTEGER')
    if cols:
        cur.execute('CREATE INDEX IF NOT EXISTS ix_channel_tests_game_check_event_id '
                    'ON channel_tests (game_check_event_id)')
    conn.commit()


def _m172_channel_avoids(conn, cur):
    """channel_avoids and sports_matches.avoid_id: a person's answer that a channel stays off a
    game, a league, a sport or every game, and which answer rejected a listing (app/channel_avoids.py,
    dev/changelog/1889). No backfill and no obligation to register (dev/changelog/686): a listing
    marked a wrong match before this step was marked by no answer, which NULL says. Re-runnable
    from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS channel_avoids (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            reach VARCHAR(8) NOT NULL,
            scope VARCHAR(8) NOT NULL,
            event_id INTEGER,
            league_id INTEGER,
            sport VARCHAR(64),
            reason VARCHAR(16) NOT NULL,
            note TEXT,
            source VARCHAR(8) NOT NULL,
            created_at DATETIME NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_channel_avoids_channel ON channel_avoids (channel_id);
        CREATE INDEX IF NOT EXISTS ix_channel_avoids_event ON channel_avoids (event_id);
    """)
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_matches)').fetchall()}
    if cols and 'avoid_id' not in cols:
        cur.execute('ALTER TABLE sports_matches ADD COLUMN avoid_id INTEGER')
    if cols:
        cur.execute('CREATE INDEX IF NOT EXISTS ix_sports_matches_avoid '
                    'ON sports_matches (avoid_id) WHERE avoid_id IS NOT NULL')
    conn.commit()


def _m173_check_line(conn, cur):
    """check_line: health checks waiting for the tester, which runs one thing at a time
    (app/check_line.py, dev/changelog/1900). A new table and nothing to backfill: nothing waited
    before this step. Re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS check_line (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            kind VARCHAR(8) NOT NULL,
            job_id INTEGER UNIQUE,
            event_id INTEGER UNIQUE,
            request TEXT NOT NULL,
            queued_at DATETIME NOT NULL
        );
    """)
    conn.commit()


def _m174_output_play_stretches(conn, cur):
    """output_feed_play_stretches: each channel an IPTV output play was on, with the provider
    login and host it streamed from (app/output_feed.py, dev/changelog/2017). A new table and
    nothing to backfill: a play written before this step kept no stretches, which its having none
    says. Re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS output_feed_play_stretches (
            id INTEGER NOT NULL PRIMARY KEY,
            play_id INTEGER NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            channel_id INTEGER,
            channel_name VARCHAR(255) NOT NULL DEFAULT '',
            account_id INTEGER,
            login_name VARCHAR(100),
            host VARCHAR(255),
            started_at DATETIME NOT NULL,
            ended_at DATETIME NOT NULL,
            seconds INTEGER NOT NULL DEFAULT 0,
            left_reason VARCHAR(32),
            program TEXT,
            program_start DATETIME,
            program_stop DATETIME,
            event_id INTEGER,
            skipped TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_output_feed_play_stretches_play
            ON output_feed_play_stretches (play_id);
        CREATE INDEX IF NOT EXISTS ix_output_feed_play_stretches_channel
            ON output_feed_play_stretches (channel_id);
    """)
    conn.commit()


_LOGINS_HEADER = re.compile(r'^CREATE TABLE "?logins"? \(')
#: The two spellings a logins table's primary key has been stored in: SQLAlchemy's (a
#: create_all() build, and every table migration 138 rebuilt from one) and migration 85's own.
_LOGINS_PK_MODEL = re.compile(r'\bid INTEGER NOT NULL,')
_LOGINS_PK_MODEL_CONSTRAINT = re.compile(r',\s*PRIMARY KEY \(id\)')
_LOGINS_PK_STEP = re.compile(r'\bid\s+INTEGER PRIMARY KEY,')
_CARRIER_COLUMNS = (('carrier_account_id', 'INTEGER'), ('login_id', 'INTEGER'),
                    ('login_name', 'VARCHAR(100)'), ('host', 'VARCHAR(255)'),
                    ('counted_on_lineup_id', 'INTEGER'))


def _logins_autoincrement_ddl(old_sql: str, tmp_name: str) -> str:
    """`logins`' stored CREATE TABLE, renamed to `tmp_name`, with AUTOINCREMENT on its primary
    key. Its own function rather than _autoincrement_ddl(): the table exists in two spellings
    (migration 85's inline key, and SQLAlchemy's table constraint under a header migration
    138's rename left quoted), and that one reads only an unquoted SQLAlchemy table. Raises
    when neither is found, for the reason _autoincrement_ddl() does."""
    new_sql, headed = _LOGINS_HEADER.subn(f'CREATE TABLE {tmp_name} (', old_sql, count=1)
    if headed and _LOGINS_PK_STEP.search(new_sql):
        return _LOGINS_PK_STEP.sub('id INTEGER PRIMARY KEY AUTOINCREMENT,', new_sql, count=1)
    if (headed and _LOGINS_PK_MODEL.search(new_sql)
            and len(_LOGINS_PK_MODEL_CONSTRAINT.findall(new_sql)) == 1):
        new_sql = _LOGINS_PK_MODEL.sub(_PK_COLUMN_NEW, new_sql, count=1)
        return _LOGINS_PK_MODEL_CONSTRAINT.sub('', new_sql, count=1)
    raise RuntimeError('Cannot rebuild the logins table with AUTOINCREMENT: its stored CREATE '
                       f'TABLE carries neither known primary key spelling. Stored DDL:\n{old_sql}')


def _m175_carrier_attribution(conn, cur):
    """Who carried it (DESIGN-provider-lineups.md 6, dev/changelog/2028).

    1. `logins` rebuilt with AUTOINCREMENT, first, so no row can be stamped with a login id
       that SQLite would hand to a later login. Its unique index is carried by the rebuild.
    2. `logins.home_account_id`, the subscription a login's usage is counted on. Ledger-gated
       backfill: the account whose playlist the login came from, else the lowest-numbered
       account holding it, which the log names since it stands in for "first added to" where
       that was never stored. A recompute over rows still NULL, so re-runnable from the top.
    3. The carrier columns on recording_segments, channel_tests, output_feed_play_stretches
       and channel_events, the per-login ledger account_stat_login_days, and
       account_stat_state.carrier_since. No backfill: who carried a past row was never
       stored, which the columns being NULL says.

    Every ADD COLUMN asks PRAGMA table_info first and the table is IF NOT EXISTS."""
    row = cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='logins'").fetchone()
    if row is not None and 'AUTOINCREMENT' not in row[0]:
        tmp_name = 'logins_autoinc_new'
        copied, carried = _rebuild_table(
            conn, cur, 'logins', _logins_autoincrement_ddl(row[0], tmp_name), tmp_name)
        conn.commit()
        log.info('Rebuilt the logins table with AUTOINCREMENT (%d row(s), %d index(es) carried '
                 'over); a deleted login\'s id is no longer re-issued', copied, carried)

    logins = {r[1] for r in cur.execute('PRAGMA table_info(logins)').fetchall()}
    registered = False
    if logins and 'home_account_id' not in logins:
        _register_backfill(conn, cur, _BF_LOGIN_HOME_ACCOUNT)
        registered = True
        cur.execute('ALTER TABLE logins ADD COLUMN home_account_id INTEGER REFERENCES accounts (id)')
        conn.commit()
    if _backfill_needed(cur, _BF_LOGIN_HOME_ACCOUNT, registered):
        cur.execute('UPDATE logins SET home_account_id = playlist_account_id '
                    'WHERE home_account_id IS NULL AND playlist_account_id IS NOT NULL')
        stood_in = cur.execute(
            'SELECT l.id, l.name, MIN(al.account_id) FROM logins l '
            'JOIN account_logins al ON al.login_id = l.id '
            'WHERE l.home_account_id IS NULL GROUP BY l.id').fetchall()
        for login_id, name, account_id in stood_in:
            cur.execute('UPDATE logins SET home_account_id = ? WHERE id = ?', (account_id, login_id))
            log.warning('Migration 175: login "%s" (#%d) came from no playlist, so its usage is '
                        'counted on account #%d, the lowest-numbered account holding it',
                        name, login_id, account_id)
        _finish_backfill(conn, cur, _BF_LOGIN_HOME_ACCOUNT)

    segments = {r[1] for r in cur.execute('PRAGMA table_info(recording_segments)').fetchall()}
    for name, ddl in _CARRIER_COLUMNS:
        if segments and name not in segments:
            cur.execute(f'ALTER TABLE recording_segments ADD COLUMN {name} {ddl}')
    tests = {r[1] for r in cur.execute('PRAGMA table_info(channel_tests)').fetchall()}
    for name, ddl in _CARRIER_COLUMNS:
        if tests and name not in tests:
            cur.execute(f'ALTER TABLE channel_tests ADD COLUMN {name} {ddl}')
    # The stretches have had the login's name and the host since migration 174.
    stretches = {r[1] for r in
                 cur.execute('PRAGMA table_info(output_feed_play_stretches)').fetchall()}
    if stretches and 'carrier_account_id' not in stretches:
        cur.execute('ALTER TABLE output_feed_play_stretches ADD COLUMN carrier_account_id INTEGER')
    if stretches and 'login_id' not in stretches:
        cur.execute('ALTER TABLE output_feed_play_stretches ADD COLUMN login_id INTEGER')
    if stretches and 'counted_on_lineup_id' not in stretches:
        cur.execute('ALTER TABLE output_feed_play_stretches ADD COLUMN counted_on_lineup_id INTEGER')
    events = {r[1] for r in cur.execute('PRAGMA table_info(channel_events)').fetchall()}
    if events and 'carrier_account_id' not in events:
        cur.execute('ALTER TABLE channel_events ADD COLUMN carrier_account_id INTEGER')
    if events and 'login_id' not in events:
        cur.execute('ALTER TABLE channel_events ADD COLUMN login_id INTEGER')
    state = {r[1] for r in cur.execute('PRAGMA table_info(account_stat_state)').fetchall()}
    if state and 'carrier_since' not in state:
        cur.execute('ALTER TABLE account_stat_state ADD COLUMN carrier_since VARCHAR(10)')
    cur.execute("""
        CREATE TABLE IF NOT EXISTS account_stat_login_days (
            id INTEGER NOT NULL PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES accounts (id),
            login_id INTEGER NOT NULL,
            day VARCHAR(10) NOT NULL,
            login_name VARCHAR(100) NOT NULL DEFAULT '',
            capture_seconds FLOAT NOT NULL DEFAULT 0,
            segments INTEGER NOT NULL DEFAULT 0,
            recordings INTEGER NOT NULL DEFAULT 0,
            stalls INTEGER NOT NULL DEFAULT 0,
            checks_passed INTEGER NOT NULL DEFAULT 0,
            checks_failed INTEGER NOT NULL DEFAULT 0,
            failovers_away INTEGER NOT NULL DEFAULT 0,
            output_seconds FLOAT NOT NULL DEFAULT 0,
            CONSTRAINT uq_account_stat_login_day UNIQUE (account_id, login_id, day)
        )""")
    conn.commit()


def _m176_provider_channels(conn, cur):
    """provider_channels and channels.provider_channel_id: one stored row per stream, with an
    id that never changes (DESIGN-provider-lineups.md 3.2, dev/changelog/2029).

    The obligation to give every channel row its provider channel is registered before the
    ALTER and discharged by provider_channels.backfill() from create_app(), since the writer
    is the fold's recompute. Until then a row's stream key is its own (duplicate_streams.
    stream_key()), so a reader sees streams of one row each and nothing wrong.

    Guarded throughout, so the step is re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS provider_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
            provider_id INTEGER,
            key_kind VARCHAR(8) NOT NULL,
            stream_key TEXT,
            merged_into_id INTEGER,
            lead_channel_id INTEGER,
            carried BOOLEAN NOT NULL DEFAULT 0,
            first_seen_at DATETIME NOT NULL,
            last_carried_at DATETIME
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_provider_channels_key
            ON provider_channels (provider_id, stream_key) WHERE key_kind = 'id';
        CREATE INDEX IF NOT EXISTS ix_provider_channels_lead
            ON provider_channels (lead_channel_id);
        CREATE INDEX IF NOT EXISTS ix_provider_channels_merged
            ON provider_channels (merged_into_id) WHERE merged_into_id IS NOT NULL;
    """)
    conn.commit()
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if not cols:
        return
    if 'provider_channel_id' not in cols:
        _register_backfill(conn, cur, _BF_PROVIDER_CHANNELS)
        cur.execute('ALTER TABLE channels ADD COLUMN provider_channel_id INTEGER')
    # Migration 180 replaces this index with a wider one; a database that already has that
    # one (a fresh build) must not gain the narrow one back here.
    if not cur.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' "
                       "AND name = 'ix_channels_provider_channel_lead'").fetchone():
        cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_provider_channel_id '
                    'ON channels (provider_channel_id)')
    conn.commit()


def _m177_group_member_channels(conn, cur):
    """channel_group_members.provider_channel_id: a group member is a provider channel, not
    one account's row of it (DESIGN-provider-lineups.md 3.2, dev/changelog/2032).

    The table is rebuilt, since its unique constraint and an index name `channel_id`. A
    member's provider channel cannot be written here: on a database crossing 176 and 177 in
    one upgrade no provider channel exists until the fold's recompute runs from create_app().
    So the old table is kept whole under GROUP_MEMBERS_BEFORE_177, every member is copied
    with its id and switches and no provider channel, and
    channel_groups.backfill_member_channels() fills the column, folds the members that are
    one stream and drops the kept table. Until it has run, a group reads as having no
    members; create_app() runs it before anything is served or scheduled.

    The obligation is registered before the rebuild, which is one transaction. Guarded on
    the old column, so the step is re-runnable from the top; a fresh build is already in
    the new shape and nothing here runs."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channel_group_members)').fetchall()}
    if not cols or 'channel_id' not in cols:
        return
    _register_backfill(conn, cur, _BF_GROUP_MEMBER_CHANNELS)
    if not conn.in_transaction:
        cur.execute('BEGIN')
    cur.execute(f'DROP TABLE IF EXISTS {GROUP_MEMBERS_BEFORE_177}')
    cur.execute(f'ALTER TABLE channel_group_members RENAME TO {GROUP_MEMBERS_BEFORE_177}')
    cur.execute('DROP INDEX IF EXISTS ix_channel_group_members_channel_id')
    cur.execute("""
        CREATE TABLE channel_group_members (
            id INTEGER NOT NULL,
            group_id INTEGER NOT NULL,
            provider_channel_id INTEGER,
            position INTEGER NOT NULL,
            recording_enabled BOOLEAN DEFAULT 0 NOT NULL,
            test_enabled BOOLEAN DEFAULT 1 NOT NULL,
            created_at DATETIME,
            PRIMARY KEY (id),
            CONSTRAINT uq_group_member UNIQUE (group_id, provider_channel_id),
            FOREIGN KEY(group_id) REFERENCES channel_groups (id)
        )""")
    cur.execute('CREATE INDEX ix_channel_group_members_provider_channel_id '
                'ON channel_group_members (provider_channel_id)')
    cur.execute(f"""
        INSERT INTO channel_group_members
            (id, group_id, position, recording_enabled, test_enabled, created_at)
        SELECT id, group_id, position, recording_enabled, test_enabled, created_at
        FROM {GROUP_MEMBERS_BEFORE_177}""")
    copied = cur.rowcount
    conn.commit()
    log.info('Migration 177: %d channel group member(s) copied into the new table; each is '
             'given its provider channel once the provider channels exist', copied)


def _m178_recording_targets(conn, cur):
    """recordings.provider_channel_id and rule_matches.provider_channel_id: a recording and a
    rule's pick are of a provider channel, and channel_id is the account's row it is on
    (DESIGN-provider-lineups.md 3.2, dev/changelog/2033).

    The columns are filled by recording_copies.backfill_targets() from create_app(): on a
    database crossing 176 and 178 in one upgrade no provider channel exists until the fold's
    recompute has run. The obligation is registered before each column is added, and each
    ALTER is guarded on its column, so the step is re-runnable from the top; a fresh build
    has both columns and owes nothing."""
    for table in ('recordings', 'rule_matches'):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if cols and 'provider_channel_id' not in cols:
            _register_backfill(conn, cur, _BF_RECORDING_TARGETS)
            cur.execute(f'ALTER TABLE {table} ADD COLUMN provider_channel_id INTEGER')
        if cols:
            cur.execute(f'CREATE INDEX IF NOT EXISTS ix_{table}_provider_channel_id '
                        f'ON {table} (provider_channel_id)')
    conn.commit()


_DYNAMIC_MEMBERS_179_DDL = """
    CREATE TABLE output_dynamic_members (
        id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
        category_id INTEGER REFERENCES output_categories (id),
        collection_id INTEGER REFERENCES channel_collections (id),
        provider_channel_id INTEGER,
        group_id INTEGER,
        state VARCHAR(16) NOT NULL,
        reason VARCHAR(255),
        state_since DATETIME NOT NULL,
        first_matched_at DATETIME NOT NULL,
        last_matched_at DATETIME,
        left_out_at DATETIME,
        sent BOOLEAN NOT NULL DEFAULT 0,
        added_at DATETIME,
        check_off_at DATETIME,
        CONSTRAINT uq_output_dynamic_member_provider_channel UNIQUE (category_id, provider_channel_id),
        CONSTRAINT uq_output_dynamic_member_group UNIQUE (category_id, group_id),
        CONSTRAINT uq_collection_member_provider_channel UNIQUE (collection_id, provider_channel_id),
        CONSTRAINT uq_collection_member_group UNIQUE (collection_id, group_id)
    )"""


def _m179_output_provider_channels(conn, cur):
    """The IPTV output points at provider channels (DESIGN-provider-lineups.md 3.2 and 9.4,
    dev/changelog/2036): provider_channels.on_output, the On the output switch of a plain
    channel, and output_dynamic_members.provider_channel_id in place of channel_id.

    Nothing can be re-keyed here: on a database crossing 176 and 179 in one upgrade no
    provider channel exists until the fold's recompute runs from create_app(). So the
    obligation is registered first, whatever tables this database has, and
    output_feed.backfill_provider_channels() discharges it: the switch, the arranged items,
    every login's channel list, the dynamic members and the picture-in-picture sources.

    output_dynamic_members is rebuilt, since its unique constraint and its index name
    channel_id. The old table is kept whole under OUTPUT_DYNAMIC_MEMBERS_BEFORE_179 and every
    row is copied with its id and no provider channel; the backfill fills the column, folds
    the members of one category that are one stream and drops the kept table. Until then a
    channel member reads as naming nothing; create_app() runs the backfill before anything is
    served. The table's AUTOINCREMENT high-water mark is carried over, so a member id, which
    is a feed id a player caches, is never issued twice.

    Guarded on the old columns, so the step is re-runnable from the top."""
    _register_backfill(conn, cur, _BF_OUTPUT_PROVIDER_CHANNELS)
    pc_cols = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
    if pc_cols and 'on_output' not in pc_cols:
        cur.execute('ALTER TABLE provider_channels ADD COLUMN on_output BOOLEAN NOT NULL DEFAULT 1')
        conn.commit()
    cols = {r[1] for r in cur.execute('PRAGMA table_info(output_dynamic_members)').fetchall()}
    if not cols or 'channel_id' not in cols:
        return
    if not conn.in_transaction:
        cur.execute('BEGIN')
    high = cur.execute("SELECT seq FROM sqlite_sequence WHERE name = 'output_dynamic_members'").fetchone()
    cur.execute(f'DROP TABLE IF EXISTS {OUTPUT_DYNAMIC_MEMBERS_BEFORE_179}')
    cur.execute(f'ALTER TABLE output_dynamic_members RENAME TO {OUTPUT_DYNAMIC_MEMBERS_BEFORE_179}')
    cur.execute('DROP INDEX IF EXISTS ix_output_dynamic_members_channel')
    cur.execute(_DYNAMIC_MEMBERS_179_DDL)
    cur.execute('CREATE INDEX ix_output_dynamic_members_provider_channel '
                'ON output_dynamic_members (provider_channel_id)')
    # The table is the one this step just built from its own DDL, where a member still names
    # its category; the model's shape came later (migrations 200 and 201).
    kept_cols = ('id, category_id, group_id, state, reason, state_since, first_matched_at, '
                 'last_matched_at, left_out_at, sent, added_at')
    cur.execute('INSERT INTO output_dynamic_members ({0}) SELECT {0} FROM {1}'.format(
        kept_cols, OUTPUT_DYNAMIC_MEMBERS_BEFORE_179))
    copied = cur.rowcount
    if high is not None and high[0] is not None:
        cur.execute("DELETE FROM sqlite_sequence WHERE name = 'output_dynamic_members'")
        cur.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('output_dynamic_members', ?)",
                    (high[0],))
    conn.commit()
    log.info('Migration 179: %d dynamic category member(s) copied into the new table; each '
             'channel among them is given its provider channel once the provider channels exist',
             copied)


#: The guide tables keyed on a provider channel. Each body is the model's, so a migrated
#: database and a fresh one agree (tests/test_migration_parity.py).
_GUIDE_TABLES_180_DDL = {
    'epg_entries': """
        CREATE TABLE epg_entries (
            id INTEGER NOT NULL,
            provider_channel_id INTEGER NOT NULL,
            title VARCHAR(512) NOT NULL,
            sub_title VARCHAR(512),
            description TEXT,
            start_time DATETIME NOT NULL,
            stop_time DATETIME NOT NULL,
            category VARCHAR(255),
            rating VARCHAR(64),
            is_live BOOLEAN,
            is_new BOOLEAN,
            duration_minutes INTEGER GENERATED ALWAYS AS (CAST((julianday(stop_time) - julianday(start_time)) * 1440 AS INTEGER)) VIRTUAL,
            source_id INTEGER,
            PRIMARY KEY (id),
            FOREIGN KEY(source_id) REFERENCES epg_sources (id)
        )""",
    'epg_alternate_entries': """
        CREATE TABLE epg_alternate_entries (
            id INTEGER NOT NULL,
            source_id INTEGER NOT NULL,
            provider_channel_id INTEGER NOT NULL,
            title VARCHAR(512) NOT NULL,
            sub_title VARCHAR(512),
            description TEXT,
            start_time DATETIME NOT NULL,
            stop_time DATETIME NOT NULL,
            category VARCHAR(255),
            rating VARCHAR(64),
            is_live BOOLEAN,
            is_new BOOLEAN,
            PRIMARY KEY (id),
            FOREIGN KEY(source_id) REFERENCES epg_sources (id)
        )""",
    'epg_channel_keys': """
        CREATE TABLE epg_channel_keys (
            id INTEGER NOT NULL,
            provider_channel_id INTEGER NOT NULL,
            source_id INTEGER NOT NULL,
            "key" VARCHAR(255),
            origin VARCHAR(16) NOT NULL,
            status VARCHAR(16) NOT NULL,
            matched_on VARCHAR(512),
            created_at DATETIME,
            updated_at DATETIME,
            PRIMARY KEY (id),
            CONSTRAINT uq_epg_channel_key UNIQUE (provider_channel_id, source_id),
            FOREIGN KEY(source_id) REFERENCES epg_sources (id)
        )""",
    'epg_channel_stretches': """
        CREATE TABLE epg_channel_stretches (
            id INTEGER NOT NULL,
            provider_channel_id INTEGER NOT NULL,
            source_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            after_source_id INTEGER,
            outcome VARCHAR(20) NOT NULL,
            updated_at DATETIME NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_epg_channel_stretch UNIQUE (provider_channel_id, source_id),
            FOREIGN KEY(source_id) REFERENCES epg_sources (id),
            FOREIGN KEY(after_source_id) REFERENCES epg_sources (id)
        )""",
    'epg_source_agreements': """
        CREATE TABLE epg_source_agreements (
            id INTEGER NOT NULL,
            provider_channel_id INTEGER NOT NULL,
            source_id INTEGER NOT NULL,
            other_source_id INTEGER NOT NULL,
            verdict VARCHAR(16) NOT NULL,
            compared INTEGER NOT NULL,
            paired INTEGER NOT NULL,
            checked_at DATETIME NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_epg_source_agreement UNIQUE (provider_channel_id, source_id, other_source_id),
            FOREIGN KEY(source_id) REFERENCES epg_sources (id),
            FOREIGN KEY(other_source_id) REFERENCES epg_sources (id)
        )""",
}
_GUIDE_INDEXES_180_DDL = (
    'CREATE INDEX IF NOT EXISTS ix_epg_entries_provider_channel_id ON epg_entries (provider_channel_id)',
    'CREATE INDEX IF NOT EXISTS ix_epg_entries_provider_channel_stop ON epg_entries (provider_channel_id, stop_time)',
    'CREATE INDEX IF NOT EXISTS ix_epg_entries_start_stop ON epg_entries (start_time, stop_time)',
    'CREATE INDEX IF NOT EXISTS ix_epg_entries_duration ON epg_entries (duration_minutes)',
    'CREATE INDEX IF NOT EXISTS ix_epg_entries_stop_time ON epg_entries (stop_time)',
    'CREATE INDEX IF NOT EXISTS ix_epg_entries_source ON epg_entries (source_id, stop_time)',
    'CREATE INDEX IF NOT EXISTS ix_epg_alt_source_provider_channel ON epg_alternate_entries (source_id, provider_channel_id)',
    'CREATE INDEX IF NOT EXISTS ix_epg_alt_provider_channel ON epg_alternate_entries (provider_channel_id)',
    'CREATE INDEX IF NOT EXISTS ix_epg_channel_keys_lower_key ON epg_channel_keys (source_id, lower("key"))',
    'CREATE INDEX IF NOT EXISTS ix_epg_channel_stretches_source ON epg_channel_stretches (source_id, outcome)',
)


def _m180_program_index(conn, cur):
    """The program search index names a provider channel (chan_prog.provider_channel_id,
    dev/changelog/2039). chan_prog is a derived cache with no source of truth in it, so the
    old shape is dropped with its FTS table and both are made again empty; nothing can fill
    them here, since epg_entries is empty until epg_sources.backfill_provider_guides() has
    run. The index's stored watermark is cleared so search_index_readiness() reads it as
    stale: searches take the unindexed path, and the backfill (or failing that the index
    janitor) rebuilds it through search_index.rebuild_search_indexes().

    Guarded on the old column, so it is a no-op on a fresh database and re-runnable."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(chan_prog)').fetchall()}
    if 'channel_id' not in cols:
        return
    from .search_index import SEARCH_INDEX_DDL, SEARCH_INDEX_PROGRAMS
    cur.execute('DROP TABLE IF EXISTS chan_prog_fts')
    cur.execute('DROP TABLE IF EXISTS chan_prog')
    for stmt in SEARCH_INDEX_DDL:
        cur.execute(stmt)
    if cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                   "AND name='search_index_state'").fetchone():
        cur.execute("UPDATE search_index_state SET source_watermark = ?, row_count = 0 "
                    "WHERE name = ?", ('rebuilt by migration 180', SEARCH_INDEX_PROGRAMS))
    conn.commit()
    log.info('Migration 180: the program search index is keyed on a provider channel and '
             'is rebuilt once the guide has been folded')


def _m180_rule_spellings(conn, cur):
    """A stored search no longer names `showdup` (dev/changelog/2039): "Show duplicates" is
    not a standing option now that a showing is its provider channel's, and a stored
    spelling is what SearchState.to_params(explicit=True) writes. The parser drops the key
    anyway (channel_search.RETIRED_STANDING), so this changes no search's answer; it keeps
    the stored text equal to what a save writes today.

    A spelling whose only standing key it was is left with `standing=`: absent means "the
    defaults", which is a different search. Rewrites only rows that carry the key, so it is
    re-runnable, and a rule's revision is not moved, since nothing about the rule changed."""
    changed = 0
    for table in ('auto_rules', 'output_dynamic_categories'):
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if 'search_params' not in cols:
            continue
        rows = cur.execute(f"SELECT id, search_params FROM {table} "
                           "WHERE search_params LIKE '%standing=showdup%'").fetchall()
        for row_id, params in rows:
            parts = [p for p in (params or '').split('&') if p and p != 'standing=showdup']
            if not any(p.startswith('standing=') for p in parts):
                parts.append('standing=')
            cur.execute(f'UPDATE {table} SET search_params = ? WHERE id = ?',
                        ('&'.join(parts), row_id))
            changed += 1
    conn.commit()
    if changed:
        log.info('Migration 180: %d stored search(es) no longer name the Show duplicates '
                 'option', changed)


def _m180_provider_guides(conn, cur):
    """The guide belongs to the provider channel (DESIGN-provider-lineups.md 8,
    dev/changelog/2039): epg_entries, epg_alternate_entries, epg_channel_keys,
    epg_channel_stretches and epg_source_agreements name a provider channel in place of a
    channel row; provider_channels gains epg_source_id (the source a guide starts with) and
    epg_source_override_id (a person's choice) and guide_resolve_owed (a merge's re-resolve
    not yet done); channel_groups gains
    guide_listings_provider_channel_id. The program search index is keyed the same way
    (_m180_program_index) and a stored rule's search loses the option that showed each
    account's copy of a showing (_m180_rule_spellings).

    Nothing can be re-keyed here: on a database crossing 176 and 180 in one upgrade no
    provider channel exists until the fold's recompute runs from create_app(), and which of
    a stream's copies' listings become its one guide is the resolver's answer, which is ORM
    code. So the obligation is registered first and epg_sources.backfill_provider_guides()
    discharges it. Each table that holds something to carry over is kept whole under its
    GUIDE_TABLES_BEFORE_180 name and a new, empty one takes its place; the backfill fills
    the new ones and drops the kept ones. Agreements are derived by the EPG check and are
    rebuilt empty. Until the backfill has run the guide reads as empty; create_app() runs it
    before anything is served.

    Guarded on the old column of each table, so the step is re-runnable from the top: the
    renames and the new tables commit together, so a run that stopped left every table
    either as it was or already renamed, and a table already renamed is not renamed again.
    A kept table is never dropped here. A table still in its old shape beside its kept name
    is something no run of this step leaves (a database restored over a newer one, or
    edited by hand), and which of the two holds the guide to carry over is not this step's
    to guess: it stops before changing anything and names both."""
    def cols(table):
        return {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}

    both = [(t, GUIDE_TABLES_BEFORE_180[t]) for t in _GUIDE_TABLES_180_DDL
            if t in GUIDE_TABLES_BEFORE_180 and 'channel_id' in cols(t)
            and cols(GUIDE_TABLES_BEFORE_180[t])]
    if both:
        pairs = ', '.join(f'{table} and {kept}' for table, kept in both)
        raise RuntimeError(
            'Migration 180 cannot move the guide to provider channels: the database holds '
            f'both the guide table as it was and a kept copy of it ({pairs}). No run of this '
            'upgrade leaves both, so one of them is from another database or was made by '
            'hand, and dropping either could lose the guide and the EPG keys with it. '
            'Nothing was changed. Restore the backup taken before the upgrade and start '
            'again; or, if the guide in the tables named first is the one to keep, drop the '
            f'kept ones ({", ".join(kept for _t, kept in both)}) and start again.')
    _register_backfill(conn, cur, _BF_PROVIDER_GUIDES)

    pc_cols = cols('provider_channels')
    if pc_cols and 'epg_source_id' not in pc_cols:
        cur.execute('ALTER TABLE provider_channels ADD COLUMN epg_source_id INTEGER')
    if pc_cols and 'epg_source_override_id' not in pc_cols:
        cur.execute('ALTER TABLE provider_channels ADD COLUMN epg_source_override_id INTEGER')
    if pc_cols and 'guide_resolve_owed' not in pc_cols:
        cur.execute('ALTER TABLE provider_channels '
                    'ADD COLUMN guide_resolve_owed BOOLEAN NOT NULL DEFAULT 0')
    if pc_cols:
        cur.execute('CREATE INDEX IF NOT EXISTS ix_provider_channels_epg_source '
                    'ON provider_channels (epg_source_id)')
    if 'provider_channel_id' in cols('channels'):
        # The wider index answers everything the one-column index did.
        cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_provider_channel_lead '
                    'ON channels (provider_channel_id, is_duplicate_loser, hidden)')
        cur.execute('DROP INDEX IF EXISTS ix_channels_provider_channel_id')
    group_cols = cols('channel_groups')
    if group_cols and 'guide_listings_provider_channel_id' not in group_cols:
        cur.execute('ALTER TABLE channel_groups '
                    'ADD COLUMN guide_listings_provider_channel_id INTEGER')
    conn.commit()

    old = [t for t in _GUIDE_TABLES_180_DDL if 'channel_id' in cols(t)]
    if old:
        if not conn.in_transaction:
            cur.execute('BEGIN')
        # An index's name is the database's, not its table's: each of the kept tables' has
        # to go before the new table's can take the name. Spelled out one statement each,
        # so the index parity scan reads them.
        cur.execute('DROP INDEX IF EXISTS ix_epg_entries_channel_id')
        cur.execute('DROP INDEX IF EXISTS ix_epg_entries_channel_stop')
        cur.execute('DROP INDEX IF EXISTS ix_epg_entries_start_stop')
        cur.execute('DROP INDEX IF EXISTS ix_epg_entries_duration')
        cur.execute('DROP INDEX IF EXISTS ix_epg_entries_stop_time')
        cur.execute('DROP INDEX IF EXISTS ix_epg_entries_source')
        cur.execute('DROP INDEX IF EXISTS ix_epg_alt_source_channel')
        cur.execute('DROP INDEX IF EXISTS ix_epg_alt_channel')
        cur.execute('DROP INDEX IF EXISTS ix_epg_channel_keys_lower_key')
        cur.execute('DROP INDEX IF EXISTS ix_epg_channel_stretches_source')
        for table in old:
            kept = GUIDE_TABLES_BEFORE_180.get(table)
            if kept is None:
                cur.execute(f'DROP TABLE {table}')
            else:
                cur.execute(f'ALTER TABLE {table} RENAME TO {kept}')
            cur.execute(_GUIDE_TABLES_180_DDL[table])
        for ddl in _GUIDE_INDEXES_180_DDL:
            cur.execute(ddl)
        conn.commit()
        log.info('Migration 180: the guide tables are keyed on a provider channel now; the '
                 'listings as they were are kept aside until the provider channels exist and '
                 'each stream\'s copies have been folded into one guide')
    _m180_program_index(conn, cur)
    _m180_rule_spellings(conn, cur)


def _m163_channel_group_delete_at(conn, cur):
    """channel_groups.delete_at: when a person wants the group and its health check deleted
    (app/channel_groups.py::set_delete_at, dev/changelog/1839). No backfill and no obligation to
    register (dev/changelog/686): NULL is "never", true of every group before this step.
    Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channel_groups)').fetchall()}
    if cols and 'delete_at' not in cols:
        cur.execute('ALTER TABLE channel_groups ADD COLUMN delete_at DATETIME')
    conn.commit()


def _m164_sports_league_badge(conn, cur):
    """sports_leagues.badge_url: a league's badge, the icon its numbered channels carry on the
    output feed (dev/changelog/1857). Filled by the league's own lookupleague call, which runs
    weekly; every league's call is made due now so an existing install has its badges within a few
    of the worker's turns rather than up to a week. That costs one call per league, at the worker's
    own pace. Re-runnable from the top: running it twice makes the calls due twice, which is the
    same thing."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_leagues)').fetchall()}
    if not cols:
        return
    if 'badge_url' not in cols:
        cur.execute('ALTER TABLE sports_leagues ADD COLUMN badge_url TEXT')
    if {r[1] for r in cur.execute('PRAGMA table_info(sports_fetches)').fetchall()}:
        now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S.%f')
        cur.execute("UPDATE sports_fetches SET next_due_at = ? WHERE kind = 'league' "
                    "AND next_due_at IS NOT NULL AND next_due_at > ?", (now, now))
    conn.commit()


def _m165_output_login_watched(conn, cur):
    """output_feed_logins.watched_seconds, last_watched_at and watched_since: how long each IPTV
    output login has watched and when it last did (dev/changelog/1858). Ledger-gated backfill
    from what Recent plays still holds (up to 30 days), matched on the username a line names, so
    `watched_since` is the oldest line the log held, or the login's creation when that is later,
    or now when the log is empty, and only lines from then on are counted. A line names the
    username as it was, so a login renamed inside the log's 30 days is not credited its lines under
    the old name. Re-runnable from the top: every value is a recompute."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    if not cols:
        return
    added = {'watched_seconds', 'last_watched_at', 'watched_since'} - cols
    if added:
        _register_backfill(conn, cur, _BF_OUTPUT_LOGIN_WATCHED)
    if 'watched_seconds' in added:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN watched_seconds INTEGER NOT NULL DEFAULT 0')
    if 'last_watched_at' in added:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN last_watched_at DATETIME')
    if 'watched_since' in added:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN watched_since DATETIME')
    conn.commit()
    if not _backfill_needed(cur, _BF_OUTPUT_LOGIN_WATCHED, bool(added)):
        return
    plays = bool(cur.execute('PRAGMA table_info(output_feed_plays)').fetchall())
    now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S.%f')
    oldest = cur.execute('SELECT MIN(at) FROM output_feed_plays').fetchone()[0] if plays else None
    reach = oldest or now
    for login_id, username, created_at in cur.execute(
            'SELECT id, username, created_at FROM output_feed_logins').fetchall():
        since = max(str(created_at), reach) if created_at else reach
        seconds, last = 0, None
        if plays:
            # Frozen literals: FEED_PLAY_ENDED and FEED_PLAY_REDIRECTED as of this step. Bounded by
            # `since` so a line from an earlier login of the same username is not counted.
            seconds = cur.execute("SELECT COALESCE(SUM(seconds), 0) FROM output_feed_plays "
                                  "WHERE kind = 'ended' AND feed_login = ? AND at >= ?",
                                  (username, since)).fetchone()[0]
            last = cur.execute("SELECT MAX(at) FROM output_feed_plays WHERE kind IN "
                               "('ended', 'redirected') AND feed_login = ? AND at >= ?",
                               (username, since)).fetchone()[0]
        cur.execute('UPDATE output_feed_logins SET watched_seconds = ?, last_watched_at = ?, '
                    'watched_since = ? WHERE id = ?', (int(seconds or 0), last, since, login_id))
    conn.commit()
    _finish_backfill(conn, cur, _BF_OUTPUT_LOGIN_WATCHED)


def _m166_output_sorts(conn, cur):
    """The rebuilt Channels on the IPTV output page (DESIGN-output-feed.md 16.10,
    dev/changelog/1866): output_categories.hidden, changed_at, item_sort and item_sort_dir, the
    one-row output_arrangement_state, channels.provider_position, and placed_auto dropped from
    both arrangement tables, since nothing reads it any more.

    Ledger-gated backfill: changed_at starts as created_at, and item_sort says which categories
    have a sort for their channels - a provider's, the built-in Uncategorized one (a provider's
    channels that came with no category) and one the owner made - and leaves it NULL for a
    league's and ChannelBin's own. Every one that has it starts on Manual, which is the order its
    channels have today: an upgrade changes no player's channel numbers, and a category made from
    here on starts In provider's order (output_arrangement._Placer.category()). Which arrived
    category is a league's is read from the league names as output_arrangement.source_key()
    normalizes them, frozen here. No row in output_arrangement_state reads as Manual, so the
    categories keep their order too. The provider's position is written by the next sync. Re-runnable from the top: every value is a
    recompute, and no web UI write can happen before this step finishes."""
    cats = {r[1] for r in cur.execute('PRAGMA table_info(output_categories)').fetchall()}
    if not cats:
        return
    added = {'hidden', 'changed_at', 'item_sort', 'item_sort_dir'} - cats
    if added:
        _register_backfill(conn, cur, _BF_OUTPUT_SORTS)
    if 'hidden' in added:
        cur.execute('ALTER TABLE output_categories ADD COLUMN hidden BOOLEAN NOT NULL DEFAULT 0')
    if 'changed_at' in added:
        cur.execute('ALTER TABLE output_categories ADD COLUMN changed_at DATETIME')
    if 'item_sort' in added:
        cur.execute('ALTER TABLE output_categories ADD COLUMN item_sort VARCHAR(16)')
    if 'item_sort_dir' in added:
        cur.execute('ALTER TABLE output_categories ADD COLUMN item_sort_dir INTEGER NOT NULL DEFAULT 1')
    if 'placed_auto' in cats:
        cur.execute('ALTER TABLE output_categories DROP COLUMN placed_auto')
    if 'placed_auto' in {r[1] for r in cur.execute('PRAGMA table_info(output_items)').fetchall()}:
        cur.execute('ALTER TABLE output_items DROP COLUMN placed_auto')
    cur.execute("""
        CREATE TABLE IF NOT EXISTS output_arrangement_state (
            id INTEGER NOT NULL PRIMARY KEY,
            category_sort VARCHAR(16) NOT NULL DEFAULT 'manual',
            category_sort_dir INTEGER NOT NULL DEFAULT 1
        )""")
    if 'provider_position' not in {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}:
        cur.execute('ALTER TABLE channels ADD COLUMN provider_position INTEGER')
    conn.commit()
    if not _backfill_needed(cur, _BF_OUTPUT_SORTS, bool(added)):
        return
    leagues = set()
    if {r[1] for r in cur.execute('PRAGMA table_info(sports_leagues)').fetchall()}:
        # Frozen copy of output_arrangement.source_key() as of this step.
        leagues = {' '.join((n or '').split()).casefold()
                   for (n,) in cur.execute('SELECT name FROM sports_leagues').fetchall()}
    cur.execute('UPDATE output_categories SET changed_at = created_at WHERE changed_at IS NULL')
    # Frozen literals: OUTPUT_CATEGORY_MADE, OUTPUT_BUILTIN_UNCATEGORIZED and OUTPUT_SORT_MANUAL
    # as of this step.
    for cat_id, origin, builtin, key in cur.execute(
            'SELECT id, origin, builtin, source_key FROM output_categories').fetchall():
        if origin == 'made' or builtin == 'uncategorized':
            sort = 'manual'
        elif builtin is not None or key in leagues:
            sort = None
        else:
            sort = 'manual'
        cur.execute('UPDATE output_categories SET item_sort = ?, item_sort_dir = 1 WHERE id = ?',
                    (sort, cat_id))
    conn.commit()
    _finish_backfill(conn, cur, _BF_OUTPUT_SORTS)


#: epg_sources as of step 148: owner_account_id nullable, owner_provider_id beside it and
#: exactly one of the two set, is_account_guide. Frozen here, compiled from the model at the
#: time; the rebuild test holds step 148's output to this text, and the column list after
#: the later steps that add to the table to a fresh build's.
_EPG_SOURCES_148_DDL = (
    'CREATE TABLE epg_sources_owner_new (\n'
    '\tid INTEGER NOT NULL, \n'
    '\tkind VARCHAR(16) NOT NULL, \n'
    '\tname VARCHAR(255) NOT NULL, \n'
    '\towner_account_id INTEGER, \n'
    '\turl VARCHAR(2048), \n'
    '\trefresh_interval_hours INTEGER, \n'
    '\tenabled BOOLEAN DEFAULT 1 NOT NULL, \n'
    '\tlast_refresh_at DATETIME, \n'
    '\tlast_success_at DATETIME, \n'
    '\trefresh_started_at DATETIME, \n'
    '\tlast_status VARCHAR(16), \n'
    '\tlast_error TEXT, \n'
    '\tentry_count INTEGER DEFAULT 0 NOT NULL, \n'
    '\tchannel_count INTEGER DEFAULT 0 NOT NULL, \n'
    '\tactive_channel_count INTEGER DEFAULT 0 NOT NULL, \n'
    '\tcreated_at DATETIME, \n'
    '\tupdated_at DATETIME, \n'
    '\towner_provider_id INTEGER, \n'
    '\tis_account_guide BOOLEAN DEFAULT 0 NOT NULL, \n'
    '\tPRIMARY KEY (id), \n'
    '\tCONSTRAINT ck_epg_sources_one_owner CHECK '
    '((owner_account_id IS NULL) != (owner_provider_id IS NULL)), \n'
    '\tFOREIGN KEY(owner_account_id) REFERENCES accounts (id), \n'
    '\tFOREIGN KEY(owner_provider_id) REFERENCES providers (id)\n'
    ')'
)


def _m148_provider_epg(conn, cur):
    """EPG sources at the provider level (DESIGN-epg-sources.md §15, dev/changelog/1721): a
    source may be owned by a provider instead of an account, a provider has an ordered list
    with one "Provider's EPG" slot, and an account on a provider follows that list or keeps
    its own order.

    epg_sources is rebuilt (SQLite cannot drop a NOT NULL in place) with the documented
    copy/drop/rename, inside one transaction. The backfill is ledger-gated and changes no
    channel's guide: every provider gets the list [Provider's EPG]; an M3U account's
    lowest-numbered owned url source becomes its own guide (the one m072 or the account form
    made); an account on a provider follows when following would leave its subscriptions
    exactly as they are, and otherwise keeps its own order. Re-runnable from the top: each
    write is skipped where its answer is already stored."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(epg_sources)').fetchall()}
    if not cols:
        return
    acct_cols = {r[1] for r in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    changed = 'owner_provider_id' not in cols or 'epg_order_mode' not in acct_cols
    if changed:
        _register_backfill(conn, cur, _BF_PROVIDER_EPG_ORDER)
    if 'owner_provider_id' not in cols:
        copied, carried = _rebuild_table(conn, cur, 'epg_sources', _EPG_SOURCES_148_DDL,
                                         'epg_sources_owner_new')
        conn.commit()
        log.info('Rebuilt epg_sources so a provider can own a source (%d row(s), %d index(es) '
                 'carried over)', copied, carried)
    if 'epg_order_mode' not in acct_cols:
        cur.execute('ALTER TABLE accounts ADD COLUMN epg_order_mode VARCHAR(8)')
    cur.executescript("""
        CREATE INDEX IF NOT EXISTS ix_epg_sources_owner_provider_id
            ON epg_sources (owner_provider_id);
        CREATE TABLE IF NOT EXISTS provider_epg_order (
            id INTEGER NOT NULL,
            provider_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            entry VARCHAR(16) NOT NULL,
            source_id INTEGER,
            PRIMARY KEY (id),
            CONSTRAINT uq_provider_epg_order_position UNIQUE (provider_id, position),
            CONSTRAINT uq_provider_epg_order_source UNIQUE (source_id),
            FOREIGN KEY(provider_id) REFERENCES providers (id),
            FOREIGN KEY(source_id) REFERENCES epg_sources (id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_provider_epg_order_own_guide
            ON provider_epg_order (provider_id) WHERE entry = 'own_guide';
    """)
    conn.commit()
    if not _backfill_needed(cur, _BF_PROVIDER_EPG_ORDER, changed):
        return
    _backfill_provider_epg(conn, cur)
    _finish_backfill(conn, cur, _BF_PROVIDER_EPG_ORDER)


def _backfill_provider_epg(conn, cur):
    """Step 148's backfill. Every write is a recompute guarded by "not stored yet", so a
    retry after a partial run redoes nothing it already did."""
    providers = [r[0] for r in cur.execute('SELECT id FROM providers').fetchall()]
    for pid in providers:
        cur.execute("INSERT INTO provider_epg_order (provider_id, position, entry, source_id) "
                    "SELECT ?, 1, 'own_guide', NULL WHERE NOT EXISTS "
                    "(SELECT 1 FROM provider_epg_order WHERE provider_id = ?)", (pid, pid))
    cur.execute("""
        UPDATE epg_sources SET is_account_guide = 1 WHERE id IN (
            SELECT MIN(s.id) FROM epg_sources s JOIN accounts a ON a.id = s.owner_account_id
            WHERE s.kind = 'url' AND a.account_type != 'xtream'
              AND NOT EXISTS (SELECT 1 FROM epg_sources m
                              WHERE m.owner_account_id = a.id AND m.is_account_guide = 1)
            GROUP BY a.id)
    """)
    modes = {'follow': 0, 'own': 0}
    for aid, kind in cur.execute(
            'SELECT id, account_type FROM accounts WHERE provider_id IS NOT NULL '
            'AND epg_order_mode IS NULL').fetchall():
        if kind == 'xtream':
            own = cur.execute("SELECT MIN(id) FROM epg_sources WHERE owner_account_id = ? "
                              "AND kind = 'provider'", (aid,)).fetchone()[0]
        else:
            own = cur.execute('SELECT MIN(id) FROM epg_sources WHERE owner_account_id = ? '
                              'AND is_account_guide = 1', (aid,)).fetchone()[0]
        present = [r[0] for r in cur.execute(
            'SELECT source_id FROM epg_source_subscriptions WHERE account_id = ? '
            'ORDER BY priority', (aid,)).fetchall()]
        following = present if own is None else [own] + [s for s in present if s != own]
        mode = 'follow' if following == present else 'own'
        modes[mode] += 1
        cur.execute('UPDATE accounts SET epg_order_mode = ? WHERE id = ?', (mode, aid))
    conn.commit()
    log.info('Backfill: %d provider EPG list(s); %d account(s) follow their provider\'s order, '
             '%d keep their own', len(providers), modes['follow'], modes['own'])


def _m135_rule_sports_sessions(conn, cur):
    """auto_rules.sports_sessions: whether a rule about a league counts its practice, qualifying and
    shootouts among its games (app/auto_rules_sports.py, dev/changelog/1633). No backfill: before this a
    session was a rule's game that nothing could match, so a rule listed it as expected and alerted that
    nothing would record it; off ends that, and on is a person's answer. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(auto_rules)').fetchall()}
    if cols and 'sports_sessions' not in cols:
        cur.execute('ALTER TABLE auto_rules ADD COLUMN sports_sessions BOOLEAN NOT NULL DEFAULT 0')
    conn.commit()


def _m127_sports_team_look(conn, cur):
    """sports_teams.color1-3, short_name and badge_url: what a sports channel's waiting screen draws
    a team in. They come from the same once-a-season lookupteam answer as the names, so every team
    holding none of them is asked again now rather than at its next season: its lookup row is made
    due and last_looked_up cleared. Re-runnable from the top: a team that already has its look is
    left alone, and asking again twice costs one call more."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_teams)').fetchall()}
    if not cols:
        conn.commit()
        return
    for column, kind in (('color1', 'VARCHAR(7)'), ('color2', 'VARCHAR(7)'), ('color3', 'VARCHAR(7)'),
                         ('short_name', 'VARCHAR(32)'), ('badge_url', 'TEXT')):
        if column not in cols:
            cur.execute(f'ALTER TABLE sports_teams ADD COLUMN {column} {kind}')
    bare = ('color1 IS NULL AND color2 IS NULL AND color3 IS NULL AND short_name IS NULL '
            'AND badge_url IS NULL AND last_looked_up IS NOT NULL')
    now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S.%f')
    cur.execute(f"UPDATE sports_fetches SET next_due_at = ? WHERE kind = 'team' AND next_due_at IS NULL "
                f"AND target IN (SELECT 'team:' || tsdb_id FROM sports_teams WHERE {bare})", (now,))
    cur.execute(f'UPDATE sports_teams SET last_looked_up = NULL WHERE {bare}')
    conn.commit()


def _m128_sports_team_own_names(conn, cur):
    """sports_teams.own_names: the names a person adds for a team on its league's page, kept apart
    from the names a lookup rewrites (dev/changelog/1580). No backfill: nobody could add one before
    this. Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_teams)').fetchall()}
    if cols and 'own_names' not in cols:
        cur.execute("ALTER TABLE sports_teams ADD COLUMN own_names TEXT NOT NULL DEFAULT '[]'")
    conn.commit()


def _m120_rule_match_event(conn, cur):
    """rule_matches: the anchor of a game recorded from an event channel (DESIGN-sports-data.md 10,
    dev/changelog/1491), with its partial unique index. No backfill: no such row exists before this.
    Re-runnable from the top."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(rule_matches)').fetchall()}
    if cols and 'sports_event_tsdb_id' not in cols:
        cur.execute('ALTER TABLE rule_matches ADD COLUMN sports_event_tsdb_id INTEGER')
    if cols and 'sports_start_from' not in cols:
        cur.execute('ALTER TABLE rule_matches ADD COLUMN sports_start_from VARCHAR(8)')
    if cols:
        cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_rule_matches_event ON rule_matches '
                    '(rule_id, sports_event_tsdb_id) WHERE sports_event_tsdb_id IS NOT NULL')
    conn.commit()


def _m118_sports_defaults(conn, cur):
    """Sports tables: every column migrations 112, 115 and 117 give a DEFAULT carries it on the
    table the database actually holds.

    create_all() runs before the migration runner and builds a new table in the model's shape,
    so a step's CREATE TABLE IF NOT EXISTS is dead on every database and the DEFAULT in its text
    reaches nobody. create_all() emits a DEFAULT only for a server_default, and the sports
    models declared a Python-side default alone until dev/docs/BUGS.md 2026-11-07
    (sports_images.tries until 2026-11-09), so every install that crossed migration 112 before
    then - fresh v0.39.0 installs and upgraded databases alike - holds these columns `NOT NULL`
    with no DEFAULT, while a build made since has one. The ORM always supplies the value; a raw
    INSERT that omits the column - what a future migration step is - aborts on the old vintage
    only, and passes the suite, whose tables have the default. The same repair migration 114
    made for account_hosts and account_logins.

    Derived from the stored DDL so every other character is kept (dev/changelog/937), and
    idempotent: a column already carrying a DEFAULT, in either order, is left alone, so a
    fresh build, an upgraded database and a run this already finished are no-ops, and a run
    interrupted between two tables finishes the rest."""
    by_table = {}
    for table, column, literal in _SPORTS_DEFAULTS:
        by_table.setdefault(table, []).append((column, literal))
    for table, columns in by_table.items():
        row = cur.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        if row is None:
            continue
        new_sql, added = row[0], []
        for column, literal in columns:
            # `name TYPE NOT NULL` with nothing after it: a fresh build's `DEFAULT x NOT
            # NULL` and the step text's `NOT NULL DEFAULT x` both fail to match.
            pattern = re.compile(rf'(\b{column}"?\s+[A-Z]+(?:\(\d+\))?)\s+NOT NULL(?!\s+DEFAULT)')
            new_sql, n = pattern.subn(lambda m: f'{m.group(1)} DEFAULT {literal} NOT NULL',
                                      new_sql, count=1)
            if n:
                added.append(column)
        if not added:
            continue
        tmp_name = f'{table}_default_new'
        renamed = re.sub(rf'^CREATE TABLE "?{table}"? \(', f'CREATE TABLE {tmp_name} (',
                         new_sql, count=1)
        if renamed == new_sql:
            raise RuntimeError(f'Cannot rebuild {table}: its stored CREATE TABLE does not '
                               f'carry the expected header. Stored DDL:\n{row[0]}')
        copied, carried = _rebuild_table(conn, cur, table, renamed, tmp_name)
        conn.commit()
        log.warning('Migration 118: rebuilt %s so %s carry the DEFAULT a fresh build has '
                    '(%d row(s), %d index(es) carried over)', table, ', '.join(added), copied,
                    carried)


def _m106_epg_scans(conn, cur):
    """The EPG similarity scan's result tables (app/epg_similarity.py, dev/changelog/1325).

    No backfill and no obligation to register (dev/changelog/686): an upgrading database
    has never been scanned, and "no scan yet" is what the page says until one runs.
    CREATE TABLE/INDEX IF NOT EXISTS throughout, so this step is re-runnable from the top."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_scans (
            id             INTEGER PRIMARY KEY,
            started_at     DATETIME NOT NULL,
            finished_at    DATETIME,
            status         VARCHAR(16) NOT NULL,
            listings_as_of DATETIME,
            listings       INTEGER,
            schedules      INTEGER,
            clusters       INTEGER,
            identical      INTEGER,
            links          INTEGER,
            elapsed_ms     INTEGER,
            error          TEXT
        )
    ''')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_scan_schedules (
            id             INTEGER PRIMARY KEY,
            scan_id        INTEGER NOT NULL REFERENCES epg_scans(id),
            source_id      INTEGER REFERENCES epg_sources(id),
            epg_id         VARCHAR(255) NOT NULL,
            spellings      TEXT,
            cluster        INTEGER NOT NULL,
            active         BOOLEAN NOT NULL,
            channel_count  INTEGER NOT NULL,
            listings       INTEGER NOT NULL,
            until          DATETIME,
            described      INTEGER NOT NULL,
            desc_chars     INTEGER NOT NULL,
            subtitled      INTEGER NOT NULL,
            marked         INTEGER NOT NULL,
            h_programs     VARCHAR(32) NOT NULL,
            h_titles       VARCHAR(32) NOT NULL,
            h_stops        VARCHAR(32) NOT NULL,
            h_subtitles    VARCHAR(32) NOT NULL,
            h_descriptions VARCHAR(32) NOT NULL,
            h_extra        VARCHAR(32) NOT NULL,
            h_exact        VARCHAR(32) NOT NULL
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_scan_schedules_scan_cluster '
                'ON epg_scan_schedules (scan_id, cluster)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_scan_schedules_scan_source_id '
                'ON epg_scan_schedules (scan_id, source_id, epg_id)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_scan_schedule_channels (
            id          INTEGER PRIMARY KEY,
            scan_id     INTEGER NOT NULL REFERENCES epg_scans(id),
            schedule_id INTEGER NOT NULL REFERENCES epg_scan_schedules(id),
            channel_id  INTEGER NOT NULL REFERENCES channels(id)
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_scan_schedule_channels_schedule '
                'ON epg_scan_schedule_channels (schedule_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_scan_schedule_channels_scan_channel '
                'ON epg_scan_schedule_channels (scan_id, channel_id)')
    cur.execute('''
        CREATE TABLE IF NOT EXISTS epg_scan_links (
            id               INTEGER PRIMARY KEY,
            scan_id          INTEGER NOT NULL REFERENCES epg_scans(id),
            a_id             INTEGER NOT NULL REFERENCES epg_scan_schedules(id),
            b_id             INTEGER NOT NULL REFERENCES epg_scan_schedules(id),
            verdict          VARCHAR(16) NOT NULL,
            compared         INTEGER NOT NULL,
            same             INTEGER NOT NULL,
            moved            INTEGER NOT NULL,
            different        INTEGER NOT NULL,
            only_a           INTEGER NOT NULL,
            only_b           INTEGER NOT NULL,
            description_gaps INTEGER NOT NULL,
            largest_move_min INTEGER
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_scan_links_a ON epg_scan_links (scan_id, a_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_epg_scan_links_b ON epg_scan_links (scan_id, b_id)')
    conn.commit()


def _m107_accounts_autoincrement(conn, cur):
    """Rebuild `accounts` with AUTOINCREMENT (dev/changelog/1373).

    Account usage day rows, blocks, hosts and logins all name an account by id, and SQLite
    handed a deleted account's id to the next account created when it had been the newest. The
    ledger fold could write a day row for an account in the moment after its delete, which a
    re-issued id then credited to the new account as usage it never produced. The fold now
    refuses a gone account in the statement that writes; this closes the reuse itself, for
    every stored account id, the same way migrations 55, 77 and 78 did for recordings, tests
    and events.

    Every install that predates the provider_id foreign key stores the primary key as the
    table's last clause, which `_autoincrement_ddl` handles beside the usual shape. The table
    carries no indexes of its own today; any it gains are carried across. Idempotent."""
    _rebuild_with_autoincrement(conn, cur, 'accounts')


#: What a Programs search meant by an absent `in` / `standing` before dev/changelog/1394, spelled
#: out rather than imported so this step keeps doing what it did when it shipped.
_M108_AIRING_FIELDS = ('epg-title', 'epg-sub', 'epg-desc')
_M108_AIRING_STANDING = ('grpdedup', 'shownoepg', 'showuntested')
#: The parameters to_params() writes after `standing`, so a written-in standing set lands where
#: the engine's own spelling puts it.
_M108_AFTER_STANDING = ('sort', 'page', 'per_page', 'grain', 'facets', 'add_to_group',
                        'replace_rec', 'rule')


def _m108_spell_out(params_text):
    """`params_text` with an absent `in` and `standing` written in as the old airing defaults,
    or None when it is not a Programs search or already names both."""
    from urllib.parse import parse_qsl, urlencode

    pairs = parse_qsl(params_text or '', keep_blank_values=True)
    keys = {k for k, _v in pairs}
    if ('grain', 'airings') not in pairs or ('in' in keys and 'standing' in keys):
        return None
    if 'in' not in keys:
        at = next((i + 1 for i, (k, _v) in enumerate(pairs) if k == 'q'), 0)
        pairs[at:at] = [('in', f) for f in _M108_AIRING_FIELDS]
    if 'standing' not in keys:
        at = next((i for i, (k, _v) in enumerate(pairs) if k in _M108_AFTER_STANDING), len(pairs))
        pairs[at:at] = [('standing', s) for s in _M108_AIRING_STANDING]
    return urlencode(pairs)


def _m108_stored_searches_explicit(conn, cur):
    """Every stored Programs search names its search fields and standing options
    (dev/changelog/1394). An auto-record rule was stored without whichever of them sat at the
    grain's default, so it meant "whatever the default is when the rule runs" - and the
    airing grain's default fields gained the channel name in this same release, which would
    have widened every such rule with nobody looking. This writes the old defaults into each
    rule, so it keeps matching what it matched; rules are stored explicitly from now on.

    Saved searches on the Search page get the same treatment, though the page has always
    written both parameters, so only a hand-made one could be missing them. A value that does
    not parse as the list of records the page writes is left alone - the page already treats
    it as nothing saved. Re-runnable from the top: a spelling that names both is untouched."""
    import json

    for rule_id, params in cur.execute('SELECT id, search_params FROM auto_rules').fetchall():
        spelled = _m108_spell_out(params)
        if spelled is not None:
            cur.execute('UPDATE auto_rules SET search_params = ? WHERE id = ?', (spelled, rule_id))
            log.info('Auto-record rule %d: wrote its search fields and standing options into '
                     'its stored search, as the defaults it has been running with', rule_id)

    row = cur.execute("SELECT value FROM user_prefs WHERE key = 'channel_search_saved'").fetchone()
    try:
        saved = json.loads(row[0]) if row and row[0] else None
    except ValueError:
        saved = None
    if not isinstance(saved, list):
        return
    changed = 0
    for rec in saved:
        if isinstance(rec, dict) and isinstance(rec.get('params'), str):
            spelled = _m108_spell_out(rec['params'])
            if spelled is not None:
                rec['params'] = spelled
                changed += 1
    if changed:
        cur.execute("UPDATE user_prefs SET value = ? WHERE key = 'channel_search_saved'",
                    (json.dumps(saved),))
        log.info('Wrote the search fields and standing options into %d saved search(es)', changed)


def _m081_account_blocks(conn, cur):
    """account_blocks: the stretches of time the user has told ChannelBin to keep off an
    account (app/account_blocks.py, dev/changelog/1151).

    No backfill and no obligation to register (dev/changelog/686): an upgrading database has
    no blocks, and "nothing is blocked" is exactly what it meant before this table existed.

    CREATE TABLE/INDEX IF NOT EXISTS throughout, so this step is re-runnable from the top."""
    cur.execute('''
        CREATE TABLE IF NOT EXISTS account_blocks (
            id           INTEGER PRIMARY KEY,
            account_id   INTEGER NOT NULL REFERENCES accounts(id),
            recording_id INTEGER REFERENCES recordings(id),
            start_time   DATETIME,
            stop_time    DATETIME,
            slots        INTEGER,
            created_at   DATETIME NOT NULL
        )
    ''')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_account_blocks_account_id '
                'ON account_blocks (account_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_account_blocks_recording_id '
                'ON account_blocks (recording_id)')
    conn.commit()


def _m095_drop_duplicate_exclusion_index(conn, cur):
    """channel_health_exclusions: drop the second unique index migration 50 left behind.

    create_all() builds the table before any step runs, with the model's
    UniqueConstraint('uq_health_exclusion') as a table constraint, which SQLite backs with an
    autoindex (origin `u`). Step 50's `CREATE UNIQUE INDEX IF NOT EXISTS uq_health_exclusion`
    then found no index under that name and added a second one over the same three columns,
    so every migrated database carried two and a fresh build one. One extra index write per
    exclusion and one line of parity drift - small, but the generic migrated-versus-fresh
    parity test is what has to stay green.

    Dropped only where an autoindex already enforces the uniqueness: on a database whose
    table step 50's own CREATE TABLE built (a bare scratch connection, no table constraint),
    the named index is the only uniqueness there is and stays."""
    indexes = cur.execute('PRAGMA index_list(channel_health_exclusions)').fetchall()
    # (seq, name, unique, origin, partial)
    has_autoindex = any(row[2] and row[3] == 'u' for row in indexes)
    has_named = any(row[1] == 'uq_health_exclusion' for row in indexes)
    if has_autoindex and has_named:
        cur.execute('DROP INDEX uq_health_exclusion')
        log.info('Migration 95: dropped the duplicate uq_health_exclusion index; the table '
                 'constraint already enforces it')
    conn.commit()


_RETIRED_STRATEGY_DEFAULT = "DEFAULT 'health_check_only'"
_CURRENT_STRATEGY_DEFAULT = "DEFAULT 'highest_score'"


def _m096_channel_groups_strategy_default(conn, cur):
    """channel_groups: the stored column DEFAULT for format_strategy reads 'highest_score'.

    Migration 71 moved every stored value off the retired `health_check_only` and the model's
    server_default moved with it, but SQLite cannot change a column default in place, so a
    database that crossed step 6 before step 71 - every real install - still carried
    `DEFAULT 'health_check_only'` in its DDL where a fresh build reads `DEFAULT
    'highest_score'`. The ORM always supplies the value; the writer that would not is a raw
    INSERT that omits the column, which is what a future migration step is, and it would
    mint a group with a strategy GROUP_FORMAT_STRATEGIES no longer contains.

    The rebuild keeps the stored DDL's every other character (dev/changelog/937's reasoning
    for deriving the new DDL from sqlite_master rather than writing it out). Idempotent: a
    table whose DDL already carries the current default is left alone, so a fresh build and
    a database this already ran on are no-ops."""
    row = cur.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='channel_groups'").fetchone()
    if row is None or _RETIRED_STRATEGY_DEFAULT not in row[0]:
        return
    tmp_name = 'channel_groups_default_new'
    new_sql = re.sub(r'^CREATE TABLE "?channel_groups"? \(', f'CREATE TABLE {tmp_name} (',
                     row[0], count=1)
    if new_sql == row[0]:
        raise RuntimeError('Cannot rebuild channel_groups: its stored CREATE TABLE does not '
                           f'carry the expected header. Stored DDL:\n{row[0]}')
    new_sql = new_sql.replace(_RETIRED_STRATEGY_DEFAULT, _CURRENT_STRATEGY_DEFAULT, 1)
    copied, carried = _rebuild_table(conn, cur, 'channel_groups', new_sql, tmp_name)
    conn.commit()
    log.warning('Migration 96: rebuilt channel_groups so its stored DEFAULT for '
                'format_strategy reads highest_score, the strategy migration 71 moved every '
                'group to (%d group(s), %d index(es) carried over)', copied, carried)


def _m097_file_move_failed_event_type(conn, cur):
    """Retype the FILE_MOVED recording events that recorded a failed move-on-complete to
    FILE_MOVE_FAILED (dev/changelog/1247) - the same shape as migration 79 for the join and
    conversion outcomes, and for the same reason: the detail page colors the event log by
    type, so a move that left the file behind rendered in the success color.

    The predicate is what the one writer of those rows put in the detail since the first
    commit: every failed move starts `Move FAILED` and no success does. GLOB rather than
    LIKE because LIKE is case-insensitive. The type names are spelled out rather than
    imported, so this step keeps doing what it did when it shipped.

    Re-runnable from the top: an UPDATE by predicate over rows still carrying the old type
    matches nothing a second time, so it needs no entry in the backfill ledger."""
    cur.execute('UPDATE recording_events SET event_type = ? '
                'WHERE event_type = ? AND detail GLOB ?',
                ('FILE_MOVE_FAILED', 'FILE_MOVED', 'Move FAILED*'))
    if cur.rowcount:
        log.info('Retyped %d FILE_MOVED event(s) to FILE_MOVE_FAILED', cur.rowcount)


def _m098_default_hide_rules(conn, cur):
    """channel_hide_rules: the global name rules that hide a provider's divider rows
    ("##### NEWS #####"), on an install that predates them (dev/changelog/1276). A fresh
    install gets the same rules from create_app()'s seed; this step is the one-time fact for
    everything older, so a rule the user deletes afterwards is never written again.

    The patterns are spelled out rather than read from channel_hiding.DEFAULT_NAME_GLOBS, so
    this step keeps writing what it wrote when it shipped. Inserting a rule hides nothing by
    itself; the obligation registered first is discharged by
    channel_hiding.apply_default_rules() from create_app().

    Re-runnable from the top: a pattern already present as a global name rule is skipped."""
    cols = {r[1] for r in cur.execute('PRAGMA table_info(channel_hide_rules)').fetchall()}
    if not cols:
        return
    _register_backfill(conn, cur, _BF_DEFAULT_HIDE_RULES)
    now = _utc_stamp()
    added = 0
    # duplicated from app/channel_hiding.py::DEFAULT_NAME_GLOBS - a shipped step freezes its data
    for pattern in ('##*##', '♬♬*♬♬', '==*==', '--*--', '[*][*]*[*][*]'):
        exists = cur.execute('SELECT 1 FROM channel_hide_rules WHERE account_id IS NULL '
                             'AND target = ? AND pattern = ?',
                             ('name_glob', pattern)).fetchone()
        if exists:
            continue
        cur.execute('INSERT INTO channel_hide_rules (account_id, target, pattern, enabled, '
                    'created_at) VALUES (NULL, ?, ?, 1, ?)', ('name_glob', pattern, now))
        added += 1
    if added:
        log.info('Added %d default hide rule(s) for provider divider rows', added)


def _m109_default_4k_tag(conn, cur):
    """tags: the built-in 4k tag, matching the superscript ᵁᴴᴰ and ᴴᴰᴿ markers, on an install
    whose tags table predates it (dev/changelog/1395). A new tags table gets the same tag from
    create_app()'s seed; this step runs once, so a 4k tag the user deletes stays deleted.

    The patterns are spelled out rather than read from database.FOUR_K_TAG_PATTERNS, so this
    step keeps writing what it wrote when it shipped. Skipped when the user already has a tag
    named 4k (any case) or a tag carrying either marker - a second tag for the same marker
    would only paint every UHD program twice. Matching is done at read time, so inserting the
    rows is the whole job."""
    if not cur.execute('PRAGMA table_info(tags)').fetchall():
        return
    # duplicated from app/database.py::FOUR_K_TAG_PATTERNS - a shipped step freezes its data
    patterns = ('ᵁᴴᴰ', 'ᴴᴰᴿ')
    if cur.execute("SELECT 1 FROM tags WHERE LOWER(name) = '4k'").fetchone():
        return
    marks = ','.join('?' * len(patterns))
    if cur.execute(f'SELECT 1 FROM tag_patterns WHERE pattern IN ({marks})',
                   patterns).fetchone():
        log.info('Did not add the built-in 4k tag: a tag already matches its markers')
        return
    cur.execute('INSERT INTO tags (name, color, created_at) VALUES (?, ?, ?)',
                ('4k', '#e8b4fb', _utc_stamp()))
    tag_id = cur.lastrowid
    cur.executemany('INSERT INTO tag_patterns (tag_id, pattern) VALUES (?, ?)',
                    [(tag_id, p) for p in patterns])
    log.info('Added the built-in 4k tag')


def _m162_mcp_events(conn, cur):
    """mcp_events: what AI apps asked the MCP server for, what it refused, and what was changed
    on the AI MCP page (app/mcp_history.py, dev/changelog/1815). No backfill: nothing was kept
    before this. Re-runnable from the top: IF NOT EXISTS."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS mcp_events (
            id INTEGER NOT NULL PRIMARY KEY,
            kind VARCHAR(16) NOT NULL,
            at DATETIME NOT NULL,
            first_at DATETIME NOT NULL,
            address VARCHAR(64) NOT NULL DEFAULT '',
            client VARCHAR(100) NOT NULL DEFAULT '',
            tool VARCHAR(64) NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            count INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS ix_mcp_events_at ON mcp_events (at);
    """)
    conn.commit()


def _m181_channel_answers(conn, cur):
    """A person's answers about a channel and the stream's score are the provider channel's
    (DESIGN-provider-lineups.md 3.2, dev/changelog/2042): provider_channels gains notes,
    default_profile_id, pace_realtime and test_enabled, and health_score with its sample
    count and instant.

    The values cannot be filled here: on a database crossing 176 and 181 in one upgrade no
    provider channel exists until the fold's recompute runs from create_app(), and the score
    is a replay of stored observations. So the obligation is registered first and
    channel_answers.backfill() discharges it. The channels columns of the same names stay:
    each carrier row keeps a copy of its channel's answers.

    Guarded per column, so the step is re-runnable from the top."""
    _register_backfill(conn, cur, _BF_CHANNEL_ANSWERS)
    have = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
    if not have:
        return
    for name, ddl in (
            ('notes', 'TEXT'),
            ('default_profile_id', 'INTEGER'),
            ('pace_realtime', 'BOOLEAN'),
            ('test_enabled', 'BOOLEAN NOT NULL DEFAULT 1'),
            ('health_score', 'FLOAT'),
            ('health_score_sample_count', 'INTEGER NOT NULL DEFAULT 0'),
            ('health_score_updated_at', 'DATETIME')):
        if name not in have:
            cur.execute(f'ALTER TABLE provider_channels ADD COLUMN {name} {ddl}')
    conn.commit()


def _m182_guide_rows(conn, cur):
    """A channel's own guide row is the provider channel's (DESIGN-provider-lineups.md 3.2,
    dev/changelog/2043): provider_channels gains in_guide and guide_sort_order.

    Filled by channel_answers.backfill(), for the reasons migration 181's answers are: no
    provider channel exists inside an upgrade that crosses 176 too, and rows of one stream
    that disagree are reported on the channel's timeline, which is ORM code. So the
    obligation is registered first. The channels columns stay: each carrier row keeps a copy.

    Guarded per column, so the step is re-runnable from the top."""
    _register_backfill(conn, cur, _BF_GUIDE_ROWS)
    have = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
    if not have:
        return
    for name, ddl in (
            ('in_guide', 'BOOLEAN NOT NULL DEFAULT 0'),
            ('guide_sort_order', 'INTEGER NOT NULL DEFAULT 0')):
        if name not in have:
            cur.execute(f'ALTER TABLE provider_channels ADD COLUMN {name} {ddl}')
    conn.commit()


def _m183_indexes(cur):
    """sports_matches' indexes in the shape migration 183 leaves, each made only when missing."""
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_sports_matches_guide ON sports_matches "
                "(event_id, provider_channel_id, program_start_time, title_key) WHERE kind = 'guide'")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_sports_matches_channel ON sports_matches "
                "(event_id, provider_channel_id) WHERE kind = 'channel_name'")
    cur.execute('CREATE INDEX IF NOT EXISTS ix_sports_matches_provider_channel '
                'ON sports_matches (provider_channel_id)')
    if _has_column(cur, 'sports_matches', 'avoid_id'):
        cur.execute('CREATE INDEX IF NOT EXISTS ix_sports_matches_avoid '
                    'ON sports_matches (avoid_id) WHERE avoid_id IS NOT NULL')


def _m183_sports_match_channels(conn, cur):
    """A sports match is of a provider channel (DESIGN-provider-lineups.md 3.2,
    dev/changelog/2044): sports_matches is keyed on provider_channel_id, and
    recordings.source_provider_channel_id names the provider channel whose listing a recording
    was made from.

    The table is rebuilt, since both unique indexes name `channel_id`. A match's provider
    channel cannot be written here: on a database crossing 176 and 183 in one upgrade no
    provider channel exists until the fold's recompute runs from create_app(). So the old
    table is kept whole under SPORTS_MATCHES_BEFORE_183, the new one starts empty, and
    sports_match.backfill_provider_channels() fills it, folding the matches of one stream's
    copies into one, and drops the kept table. Until it has run no game has a match;
    create_app() runs it before anything is served or scheduled.

    The obligation is registered before the rebuild, which is one transaction. Guarded on the
    old column, so the step is re-runnable from the top; a fresh build is already in the new
    shape and owes nothing."""
    rec_cols = {r[1] for r in cur.execute('PRAGMA table_info(recordings)').fetchall()}
    cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_matches)').fetchall()}
    rebuild = bool(cols) and 'channel_id' in cols
    add_source = bool(rec_cols) and 'source_provider_channel_id' not in rec_cols
    if rebuild or add_source:
        _register_backfill(conn, cur, _BF_SPORTS_MATCH_CHANNELS)
    if add_source:
        cur.execute('ALTER TABLE recordings ADD COLUMN source_provider_channel_id INTEGER')
        conn.commit()
    if not rebuild:
        # A table step 115 made in the new shape, on a database that started below it, has
        # no index yet; on a fresh build each of these is already there.
        if cols:
            _m183_indexes(cur)
            conn.commit()
        return
    if not conn.in_transaction:
        cur.execute('BEGIN')
    cur.execute(f'DROP TABLE IF EXISTS {SPORTS_MATCHES_BEFORE_183}')
    cur.execute(f'ALTER TABLE sports_matches RENAME TO {SPORTS_MATCHES_BEFORE_183}')
    for index in ('uq_sports_matches_guide', 'uq_sports_matches_channel', 'ix_sports_matches_channel',
                  'ix_sports_matches_avoid'):
        cur.execute(f'DROP INDEX IF EXISTS {index}')
    cur.execute("""
        CREATE TABLE sports_matches (
            id INTEGER NOT NULL PRIMARY KEY,
            event_id INTEGER NOT NULL REFERENCES sports_events (id),
            provider_channel_id INTEGER NOT NULL,
            kind VARCHAR(16) NOT NULL,
            program_start_time DATETIME,
            program_stop_time DATETIME,
            title_key VARCHAR(512),
            episode_key VARCHAR(512) NOT NULL DEFAULT '',
            program_title VARCHAR(512),
            program_sub_title VARCHAR(512),
            strength VARCHAR(8) NOT NULL,
            airing VARCHAR(8) NOT NULL,
            reason TEXT NOT NULL,
            first_seen DATETIME,
            last_seen DATETIME,
            gone_since DATETIME,
            rejected_at DATETIME,
            avoid_id INTEGER
        )""")
    _m183_indexes(cur)
    conn.commit()
    log.info('Migration 183: sports_matches rebuilt on the provider channel; the matches it held '
             'are folded in once the provider channels exist')


def _m184_provider_lineups(conn, cur):
    """Lineups: a curated channel list a provider owns (DESIGN-provider-lineups.md 3.3, 5,
    dev/changelog/2046). Four new tables, what the placement writes on provider_channels,
    and a person's two switches on a provider (one of them on an account that is on none).

    Nothing is backfilled: no lineup exists until a person adds one, the new provider_channels
    columns mean "no lineup names it" at their defaults, and the switches start at theirs.
    Guarded throughout, so the step is re-runnable from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS provider_lineups (
            id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
            name VARCHAR(255) NOT NULL,
            owner_provider_id INTEGER,
            owner_account_id INTEGER,
            url VARCHAR(2048) NOT NULL,
            epg_source_id INTEGER,
            refresh_interval_hours INTEGER NOT NULL DEFAULT 24,
            enabled BOOLEAN NOT NULL DEFAULT 1,
            last_refresh_at DATETIME,
            last_success_at DATETIME,
            last_status VARCHAR(16),
            last_error TEXT,
            entry_count INTEGER NOT NULL DEFAULT 0,
            carried_count INTEGER NOT NULL DEFAULT 0,
            uncarried_count INTEGER NOT NULL DEFAULT 0,
            no_id_count INTEGER NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL,
            CONSTRAINT ck_provider_lineups_one_owner
                CHECK ((owner_account_id IS NULL) != (owner_provider_id IS NULL))
        );
        CREATE INDEX IF NOT EXISTS ix_provider_lineups_owner_provider_id
            ON provider_lineups (owner_provider_id);
        CREATE INDEX IF NOT EXISTS ix_provider_lineups_owner_account_id
            ON provider_lineups (owner_account_id);
        CREATE TABLE IF NOT EXISTS provider_lineup_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
            lineup_id INTEGER NOT NULL,
            file_id TEXT,
            from_channel_id INTEGER,
            position INTEGER NOT NULL,
            stream_key TEXT,
            provider_channel_id INTEGER,
            carried BOOLEAN,
            name VARCHAR(512) NOT NULL,
            category VARCHAR(255),
            logo_url VARCHAR(2048),
            guide_id VARCHAR(255),
            tags TEXT,
            hidden BOOLEAN NOT NULL DEFAULT 0,
            hidden_reason VARCHAR(32),
            hidden_override BOOLEAN,
            first_seen_at DATETIME NOT NULL,
            last_seen_at DATETIME NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_provider_lineup_entries_lineup
            ON provider_lineup_entries (lineup_id, position);
        CREATE INDEX IF NOT EXISTS ix_provider_lineup_entries_channel
            ON provider_lineup_entries (provider_channel_id);
        CREATE TABLE IF NOT EXISTS provider_listing_order (
            id INTEGER NOT NULL PRIMARY KEY,
            provider_id INTEGER,
            account_id INTEGER,
            position INTEGER NOT NULL,
            entry VARCHAR(16) NOT NULL,
            lineup_id INTEGER,
            CONSTRAINT ck_provider_listing_order_one_owner
                CHECK ((account_id IS NULL) != (provider_id IS NULL))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_provider_listing_order_lineup
            ON provider_listing_order (lineup_id) WHERE lineup_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_provider_listing_order_provider
            ON provider_listing_order (provider_id, position);
        CREATE INDEX IF NOT EXISTS ix_provider_listing_order_account
            ON provider_listing_order (account_id, position);
        CREATE TABLE IF NOT EXISTS provider_lineup_events (
            id INTEGER NOT NULL PRIMARY KEY,
            lineup_id INTEGER,
            provider_id INTEGER,
            account_id INTEGER,
            kind VARCHAR(32) NOT NULL,
            detail TEXT NOT NULL,
            extra_data TEXT,
            created_at DATETIME NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_provider_lineup_events_lineup
            ON provider_lineup_events (lineup_id, created_at);
    """)
    conn.commit()
    have = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
    for name, ddl in (
            ('name', 'VARCHAR(512)'),
            ('logo_url', 'VARCHAR(2048)'),
            ('named_by_lineup_id', 'INTEGER'),
            ('listed', 'BOOLEAN NOT NULL DEFAULT 0')):
        if have and name not in have:
            cur.execute(f'ALTER TABLE provider_channels ADD COLUMN {name} {ddl}')
    have = {r[1] for r in cur.execute('PRAGMA table_info(providers)').fetchall()}
    for name, ddl in (
            ('show_outside_lineups', 'BOOLEAN NOT NULL DEFAULT 0'),
            ('hide_uncarried', 'BOOLEAN NOT NULL DEFAULT 1')):
        if have and name not in have:
            cur.execute(f'ALTER TABLE providers ADD COLUMN {name} {ddl}')
    have = {r[1] for r in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    if have and 'show_outside_lineups' not in have:
        cur.execute('ALTER TABLE accounts ADD COLUMN show_outside_lineups '
                    'BOOLEAN NOT NULL DEFAULT 0')
    conn.commit()


def _m185_channel_list_copies(conn, cur):
    """channels.lineup_place and channels.stream_carried: a copy, on every account's row, of
    what the placement says of its provider channel and of that channel's `carried` (DESIGN-provider-lineups.md 5.3, 4.2,
    dev/changelog/2047), so a search leaves a row out on either without reading
    provider_channels per row.

    Both copies are derived from provider_channels in the two statements below, which change
    only a row whose copy is wrong, so the step is re-runnable from the top and needs no
    obligation of its own. Their writers afterward are provider_lineups.place() and
    provider_channels._write_facts()."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if not have:
        return
    for name, ddl in (('lineup_place', 'INTEGER NOT NULL DEFAULT 0'),
                      ('stream_carried', 'BOOLEAN NOT NULL DEFAULT 1')):
        if name not in have:
            cur.execute(f'ALTER TABLE channels ADD COLUMN {name} {ddl}')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_lineup_place '
                'ON channels (id) WHERE lineup_place != 0')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_stream_not_carried '
                'ON channels (id) WHERE stream_carried = 0')
    pc_cols = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
    if 'provider_channel_id' in have and 'carried' in pc_cols:
        cur.execute('UPDATE channels SET stream_carried = 0 WHERE stream_carried = 1 AND '
                    'provider_channel_id IN (SELECT id FROM provider_channels WHERE carried = 0)')
        if 'listed' in pc_cols:
            # 1 and 2 are LINEUP_PLACE_NAMED and LINEUP_PLACE_HIDDEN as they were at this
            # version; the placement rewrites any copy that is wrong at its next run.
            cur.execute('UPDATE channels SET lineup_place = 1 WHERE lineup_place != 1 AND '
                        'provider_channel_id IN (SELECT id FROM provider_channels '
                        'WHERE listed AND named_by_lineup_id IS NOT NULL)')
            cur.execute('UPDATE channels SET lineup_place = 2 WHERE lineup_place != 2 AND '
                        'provider_channel_id IN (SELECT id FROM provider_channels '
                        'WHERE listed AND named_by_lineup_id IS NULL)')
    conn.commit()


def _m196_channel_shown_names(conn, cur):
    """channels.lineup_name, .lineup_category and .lineup_logo_url: a copy, on every
    account's row, of the name, first category and logo a lineup shows its provider channel
    under, and the name index moved onto the shown name, so the search's name and category
    sorts order rows by what is on screen, the default sort still walks an index, and a
    page draws the lineup's name and logo from the row it holds (dev/changelog/2228, 2231).

    The index's expression and channel_search.shown_name_expr() are load-bearingly the
    same expression, as migration 40's were. ix_channels_lower_name indexed the row's own
    name alone and nothing orders by that any more.

    The copies are derived from provider_channels and the lineups' entries in the one
    statement below, which changes only a row whose copy is wrong, so the step is
    re-runnable from the top and needs no obligation of its own. 0 and 1 are
    LINEUP_PLACE_NONE and LINEUP_PLACE_NAMED as they were at this version. Their writer
    afterward is provider_lineups.place()."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if not have:
        return
    for name, ddl in (('lineup_name', 'VARCHAR(512)'), ('lineup_category', 'VARCHAR(255)'),
                      ('lineup_logo_url', 'VARCHAR(2048)')):
        if name not in have:
            cur.execute(f'ALTER TABLE channels ADD COLUMN {name} {ddl}')
    tables = {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    pc_cols = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
    if ({'provider_channel_id', 'lineup_place'} <= have
            and {'listed', 'named_by_lineup_id'} <= pc_cols
            and {'provider_lineup_entries', 'provider_lineups',
                 'provider_listing_order'} <= tables):
        cur.execute("""
            UPDATE channels SET lineup_name = shown.name, lineup_category = shown.category,
                                lineup_logo_url = shown.logo
            FROM (SELECT pc.id AS pc_id, nullif(pc.name, '') AS name,
                         CASE WHEN nullif(pc.name, '') IS NULL THEN NULL
                              ELSE coalesce((
                                  SELECT e.category FROM provider_lineup_entries AS e
                                  JOIN provider_lineups AS l ON l.id = e.lineup_id
                                  LEFT JOIN provider_listing_order AS o ON o.lineup_id = l.id
                                  WHERE e.provider_channel_id = pc.id AND l.enabled
                                    AND e.hidden = 0 AND e.category IS NOT NULL
                                    AND e.category != ''
                                  ORDER BY o.position, e.position, e.id LIMIT 1), '')
                         END AS category,
                         nullif(pc.logo_url, '') AS logo
                  FROM provider_channels AS pc
                  WHERE pc.listed AND pc.named_by_lineup_id IS NOT NULL) AS shown
            WHERE channels.lineup_place != 0 AND channels.lineup_place = 1
              AND channels.provider_channel_id = shown.pc_id
              AND (channels.lineup_name IS NOT shown.name
                   OR channels.lineup_category IS NOT shown.category
                   OR channels.lineup_logo_url IS NOT shown.logo)""")
    cur.execute('CREATE INDEX IF NOT EXISTS ix_channels_lower_shown_name '
                'ON channels (lower(coalesce(lineup_name, name)), id)')
    cur.execute('DROP INDEX IF EXISTS ix_channels_lower_name')
    conn.commit()


def _m197_logo_files(conn, cur):
    """logo_files: the logos the logo routes fetched and kept, one row per address
    (app/logo_cache.py, dev/changelog/2232). CREATE TABLE IF NOT EXISTS, so the step is
    re-runnable from the top; the UNIQUE on `url` is its only index."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS logo_files (
            id INTEGER NOT NULL PRIMARY KEY,
            url VARCHAR(2048) NOT NULL,
            file_name VARCHAR(64),
            tried_at DATETIME NOT NULL,
            UNIQUE (url)
        )""")
    conn.commit()


def _m198_subscription_end_dates(conn, cur):
    """accounts.exp_date_override, logins.exp_date_override: the end date a person gives an
    IPTV subscription (dev/changelog/2240); logins.provider_exp_date, provider_status,
    provider_read_at, provider_read_error: what the provider said about a login typed by
    hand (dev/changelog/2241). All nullable, nothing backfilled. Guarded ADD COLUMN, so
    the step re-runs from the top."""
    accounts = {row[1] for row in cur.execute('PRAGMA table_info(accounts)').fetchall()}
    if 'exp_date_override' not in accounts:
        cur.execute('ALTER TABLE accounts ADD COLUMN exp_date_override DATE')
    logins = {row[1] for row in cur.execute('PRAGMA table_info(logins)').fetchall()}
    if 'exp_date_override' not in logins:
        cur.execute('ALTER TABLE logins ADD COLUMN exp_date_override DATE')
    if 'provider_exp_date' not in logins:
        cur.execute('ALTER TABLE logins ADD COLUMN provider_exp_date DATETIME')
    if 'provider_status' not in logins:
        cur.execute('ALTER TABLE logins ADD COLUMN provider_status VARCHAR(32)')
    if 'provider_read_at' not in logins:
        cur.execute('ALTER TABLE logins ADD COLUMN provider_read_at DATETIME')
    if 'provider_read_error' not in logins:
        cur.execute('ALTER TABLE logins ADD COLUMN provider_read_error VARCHAR(255)')
    conn.commit()


#: output_dynamic_members and output_category_changes with an owner that is a dynamic category
#: or a channel collection. Each body is the model's, so a migrated database and a fresh one
#: agree (tests/test_migration_parity.py).
_COLLECTION_TABLES_200 = {
    'output_dynamic_members': ("""
        CREATE TABLE output_dynamic_members (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER REFERENCES output_categories (id),
            collection_id INTEGER REFERENCES channel_collections (id),
            provider_channel_id INTEGER,
            group_id INTEGER,
            state VARCHAR(16) NOT NULL,
            reason VARCHAR(255),
            state_since DATETIME NOT NULL,
            first_matched_at DATETIME NOT NULL,
            last_matched_at DATETIME,
            left_out_at DATETIME,
            sent BOOLEAN NOT NULL DEFAULT 0,
            added_at DATETIME,
            check_off_at DATETIME,
            CONSTRAINT uq_output_dynamic_member_provider_channel UNIQUE (category_id, provider_channel_id),
            CONSTRAINT uq_output_dynamic_member_group UNIQUE (category_id, group_id),
            CONSTRAINT uq_collection_member_provider_channel UNIQUE (collection_id, provider_channel_id),
            CONSTRAINT uq_collection_member_group UNIQUE (collection_id, group_id)
        )""", ('id', 'category_id', 'provider_channel_id', 'group_id', 'state', 'reason', 'state_since',
               'first_matched_at', 'last_matched_at', 'left_out_at', 'sent', 'added_at'),
        (('ix_output_dynamic_members_provider_channel', 'provider_channel_id'),)),
    'output_category_changes': ("""
        CREATE TABLE output_category_changes (
            id INTEGER NOT NULL PRIMARY KEY,
            category_id INTEGER REFERENCES output_categories (id),
            collection_id INTEGER REFERENCES channel_collections (id),
            at DATETIME NOT NULL,
            "trigger" VARCHAR(16) NOT NULL,
            trigger_label VARCHAR(255),
            joined INTEGER NOT NULL DEFAULT 0,
            "left" INTEGER NOT NULL DEFAULT 0,
            new_waiting INTEGER NOT NULL DEFAULT 0,
            no_longer_match INTEGER NOT NULL DEFAULT 0
        )""", ('id', 'category_id', 'at', '"trigger"', 'trigger_label', 'joined', '"left"', 'new_waiting',
               'no_longer_match'),
        (('ix_output_category_changes_category_at', 'category_id, at'),
         ('ix_output_category_changes_collection_at', 'collection_id, at'))),
}


def _m200_channel_collections(conn, cur):
    """Channel collections (DESIGN-collections.md 5, dev/changelog/2260): a member row and a
    history line belong to a dynamic category or to a channel collection, so `category_id`
    stops being NOT NULL on both tables and `collection_id` joins it; a member gains
    `check_off_at`; a health check gains `collection_id`, one job per collection. The
    channel_collections table itself is new and comes from create_all().

    SQLite cannot drop a NOT NULL, so the two tables are rebuilt. Every row is copied with its
    id, and output_dynamic_members keeps its AUTOINCREMENT high-water mark: a member's id is a
    feed id an IPTV player caches, so none changes and none is ever issued twice. No row's
    content changes, so there is nothing to backfill and no obligation to register
    (dev/changelog/686): each rebuild is one transaction, guarded on the new column, and the
    step is re-runnable from the top."""
    for table, (ddl, columns, indexes) in _COLLECTION_TABLES_200.items():
        cols = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if not cols or 'collection_id' in cols:
            continue
        tmp = f'{table}_m200'
        names = ', '.join(columns)
        if not conn.in_transaction:
            cur.execute('BEGIN')
        high = cur.execute('SELECT seq FROM sqlite_sequence WHERE name = ?', (table,)).fetchone() \
            if 'AUTOINCREMENT' in ddl else None
        before = cur.execute(f'SELECT COUNT(*), MAX(id) FROM {table}').fetchone()
        # The new table is built under a temporary name and renamed into place (SQLite's
        # documented order). Renaming the live table away instead would rewrite every other
        # table's reference to it, and output_category_change_rows would be left pointing at
        # a table this step then drops.
        cur.execute(f'DROP TABLE IF EXISTS {tmp}')
        cur.execute(ddl.replace(f'CREATE TABLE {table} (', f'CREATE TABLE {tmp} (', 1))
        cur.execute(f'INSERT INTO {tmp} ({names}) SELECT {names} FROM {table}')
        copied = cur.rowcount
        after = cur.execute(f'SELECT COUNT(*), MAX(id) FROM {tmp}').fetchone()
        if tuple(before) != tuple(after):
            conn.rollback()
            raise RuntimeError(f'Migration 200: {table} did not copy whole ({before} before, {after} '
                               'after); nothing was changed')
        cur.execute(f'DROP TABLE {table}')
        cur.execute(f'ALTER TABLE {tmp} RENAME TO {table}')
        if high is not None and high[0] is not None:
            cur.execute('DELETE FROM sqlite_sequence WHERE name IN (?, ?)', (table, tmp))
            cur.execute('INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)', (table, high[0]))
        for index, on in indexes:
            cur.execute(f'CREATE INDEX IF NOT EXISTS {index} ON {table} ({on})')
        conn.commit()
        log.info('Migration 200: %s rebuilt with an owner that is a category or a channel collection; '
                 '%d row(s) copied, every id kept', table, copied)
    job_cols = {r[1] for r in cur.execute('PRAGMA table_info(on_demand_test_jobs)').fetchall()}
    if job_cols and 'collection_id' not in job_cols:
        cur.execute('ALTER TABLE on_demand_test_jobs ADD COLUMN collection_id INTEGER '
                    'REFERENCES channel_collections (id)')
    if job_cols:
        cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_on_demand_test_jobs_collection '
                    'ON on_demand_test_jobs (collection_id)')
    conn.commit()


#: (table, column) a step removed by rebuilding the table, where ALTER TABLE cannot (a column a
#: foreign key names). tests/test_migration_parity.py reads this beside the DROP COLUMN
#: statements it finds, so an earlier step's CREATE TABLE may still carry the column.
REBUILT_WITHOUT_COLUMNS = (
    ('output_dynamic_members', 'category_id'),
    ('output_category_changes', 'category_id'),
    ('on_demand_test_jobs', 'output_category_id'),
)

#: The three tables migration 201 rebuilds, each in the model's shape: the table, its CREATE
#: TABLE, and the column the rebuild leaves behind.
_CATEGORY_OWNER_TABLES_201 = (
    ('output_dynamic_members', """
        CREATE TABLE output_dynamic_members (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            collection_id INTEGER REFERENCES channel_collections (id),
            provider_channel_id INTEGER,
            group_id INTEGER,
            state VARCHAR(16) NOT NULL,
            reason VARCHAR(255),
            state_since DATETIME NOT NULL,
            first_matched_at DATETIME NOT NULL,
            last_matched_at DATETIME,
            left_out_at DATETIME,
            sent BOOLEAN NOT NULL DEFAULT 0,
            added_at DATETIME,
            check_off_at DATETIME,
            output_off_at DATETIME,
            CONSTRAINT uq_collection_member_provider_channel UNIQUE (collection_id, provider_channel_id),
            CONSTRAINT uq_collection_member_group UNIQUE (collection_id, group_id)
        )""", 'category_id'),
    ('output_category_changes', """
        CREATE TABLE output_category_changes (
            id INTEGER NOT NULL PRIMARY KEY,
            collection_id INTEGER REFERENCES channel_collections (id),
            at DATETIME NOT NULL,
            "trigger" VARCHAR(16) NOT NULL,
            trigger_label VARCHAR(255),
            joined INTEGER NOT NULL DEFAULT 0,
            "left" INTEGER NOT NULL DEFAULT 0,
            new_waiting INTEGER NOT NULL DEFAULT 0,
            no_longer_match INTEGER NOT NULL DEFAULT 0
        )""", 'category_id'),
    ('on_demand_test_jobs', """
        CREATE TABLE on_demand_test_jobs (
            id INTEGER NOT NULL PRIMARY KEY,
            name VARCHAR(512) NOT NULL,
            is_system BOOLEAN NOT NULL DEFAULT 0,
            status VARCHAR(32) NOT NULL,
            created_at DATETIME,
            scheduled_start_time DATETIME,
            completed_at DATETIME,
            recurring BOOLEAN NOT NULL DEFAULT 0,
            recur_day INTEGER,
            recur_hour INTEGER,
            recur_minute INTEGER,
            recur_paused BOOLEAN NOT NULL DEFAULT 0,
            status_before_schedule VARCHAR(32),
            recur_use_window BOOLEAN NOT NULL DEFAULT 0,
            last_full_run_at DATETIME,
            window_skip_until DATETIME,
            group_id INTEGER REFERENCES channel_groups (id),
            collection_id INTEGER REFERENCES channel_collections (id),
            scheduler_job_id VARCHAR(255),
            profile_id INTEGER REFERENCES health_check_profiles (id)
        )""", 'output_category_id'),
)


def _rebuild_without_201(conn, cur, table: str, ddl: str, gone: str) -> None:
    """Rebuild `table` into `ddl` without its column `gone`, in one transaction: every other
    column copied by name with its id, the AUTOINCREMENT high-water mark kept, and every index
    that does not name the column made again. The new table is built under a temporary name
    and renamed into place (SQLite's documented order), so no other table's reference to it is
    rewritten. Refuses, changing nothing, while any row still has a value in `gone`."""
    old_cols = [r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()]
    if gone not in old_cols:
        return
    tmp = f'{table}_m201'
    if not conn.in_transaction:
        cur.execute('BEGIN')
    left = cur.execute(f'SELECT COUNT(*) FROM {table} WHERE {gone} IS NOT NULL').fetchone()[0]
    if left:
        conn.rollback()
        raise RuntimeError(f'Migration 201: {left} row(s) of {table} still name a category in {gone}; '
                           'nothing was rebuilt')
    index_sql = [r[0] for r in cur.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL "
        "ORDER BY name", (table,)) if not re.search(rf'\b{gone}\b', r[0])]
    high = cur.execute('SELECT seq FROM sqlite_sequence WHERE name = ?', (table,)).fetchone() \
        if 'AUTOINCREMENT' in ddl else None
    before = cur.execute(f'SELECT COUNT(*), MAX(id) FROM {table}').fetchone()
    cur.execute(f'DROP TABLE IF EXISTS {tmp}')
    cur.execute(ddl.replace(f'CREATE TABLE {table} (', f'CREATE TABLE {tmp} (', 1))
    new_cols = {r[1] for r in cur.execute(f'PRAGMA table_info({tmp})').fetchall()}
    names = ', '.join(f'"{c}"' for c in old_cols if c in new_cols)
    cur.execute(f'INSERT INTO {tmp} ({names}) SELECT {names} FROM {table}')
    copied = cur.rowcount
    after = cur.execute(f'SELECT COUNT(*), MAX(id) FROM {tmp}').fetchone()
    if tuple(before) != tuple(after):
        conn.rollback()
        raise RuntimeError(f'Migration 201: {table} did not copy whole ({before} before, {after} '
                           'after); nothing was changed')
    cur.execute(f'DROP TABLE {table}')
    cur.execute(f'ALTER TABLE {tmp} RENAME TO {table}')
    if high is not None and high[0] is not None:
        cur.execute('DELETE FROM sqlite_sequence WHERE name IN (?, ?)', (table, tmp))
        cur.execute('INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)', (table, high[0]))
    for sql in index_sql:
        cur.execute(sql)
    conn.commit()
    log.info('Migration 201: %s rebuilt without %s; %d row(s) copied, every id kept', table, gone, copied)


def _m204_player_devices(conn, cur):
    """player_devices: the TVs paired through the player API (app/player_api.py,
    dev/changelog/2292). Starts empty. CREATE ... IF NOT EXISTS, so the step re-runs from the
    top."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS player_devices (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(100) NOT NULL,
            token_hash VARCHAR(64) NOT NULL,
            login_id INTEGER NOT NULL,
            paired_at DATETIME NOT NULL,
            last_seen_at DATETIME,
            last_address VARCHAR(64),
            app_version VARCHAR(40),
            UNIQUE (token_hash),
            FOREIGN KEY(login_id) REFERENCES output_feed_logins (id)
        )""")
    cur.execute('CREATE INDEX IF NOT EXISTS ix_player_devices_login_id ON player_devices (login_id)')
    conn.commit()


def _m211_tests_outside_game(conn, cur):
    """channel_tests.not_counted: 'before_game' becomes 'outside_game', and the tests on record
    are read again under the wider rule (dev/changelog/2372). Which they are is asked of models
    that do not exist here, so the step registers that as an obligation, first, and
    event_channels.backfill_outside_game() answers it once, from create_app(). A test already
    left out stays left out. Re-runnable from the top."""
    if not _has_column(cur, 'channel_tests', 'not_counted'):
        return
    _register_backfill(conn, cur, _BF_OUTSIDE_GAME_TESTS)
    cur.execute("UPDATE channel_tests SET not_counted = 'outside_game' WHERE not_counted = 'before_game'")
    conn.commit()


def _m213_tv_hides_quiet(conn, cur):
    """output_categories.tv_hide_quiet + tv_hours_before: whether ChannelBin TV hides a category's
    channels with nothing on (output_arrangement.tv_hides(), dev/changelog/2376). Both start NULL,
    nobody has chosen. Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(output_categories)').fetchall()}
    for column, kind in (('tv_hide_quiet', 'BOOLEAN'), ('tv_hours_before', 'INTEGER')):
        if have and column not in have:
            cur.execute(f'ALTER TABLE output_categories ADD COLUMN {column} {kind}')
    conn.commit()


def _m214_tv_sorts_events(conn, cur):
    """output_categories.tv_sort_events: whether ChannelBin TV lists a league category's sports
    channels by when their games start (output_arrangement.tv_sorting()). On for every category.
    Re-runnable: the ADD COLUMN asks PRAGMA table_info first."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(output_categories)').fetchall()}
    if have and 'tv_sort_events' not in have:
        cur.execute('ALTER TABLE output_categories ADD COLUMN tv_sort_events BOOLEAN NOT NULL DEFAULT 1')
    conn.commit()


def _m215_tv_sorts_events_by_default(conn, cur):
    """output_categories.tv_sort_events starts on (dev/changelog/2378). Migration 214 first added it off.
    No release had that, so on a database that ran it the column is made again with the new default.
    Re-runnable from the top: one already on by default is left alone, and one dropped by a run that
    stopped there is added."""
    have = {r[1]: r[4] for r in cur.execute('PRAGMA table_info(output_categories)').fetchall()}
    if have and have.get('tv_sort_events') != '1':
        if 'tv_sort_events' in have:
            cur.execute('ALTER TABLE output_categories DROP COLUMN tv_sort_events')
        cur.execute('ALTER TABLE output_categories ADD COLUMN tv_sort_events BOOLEAN NOT NULL DEFAULT 1')
    conn.commit()


def _m218_shared_time(conn, cur):
    """output_feed_play_stretches.account_seconds + output_feed_plays.shared_with: what of a play's
    time counts on the account when several shared one connection, and who shared it
    (output_feed._count_time_locked(), dev/changelog/2397). NULL on every play from before, which
    counts all its time. Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    for table, column, kind in (('output_feed_play_stretches', 'account_seconds', 'INTEGER'),
                                ('output_feed_plays', 'shared_with', 'TEXT')):
        have = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if have and column not in have:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')
    conn.commit()


def _m219_stretch_rode_recording(conn, cur):
    """output_feed_play_stretches.rode_recording_id: the recording whose file a stretch of a
    play was read from in place of a provider connection (output_feed's rider,
    DESIGN-shared-connection.md 8). NULL on every stretch from before, which is the truth:
    none rode one. Re-runnable from the top: the ADD COLUMN asks PRAGMA table_info first."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_play_stretches)').fetchall()}
    if have and 'rode_recording_id' not in have:
        cur.execute('ALTER TABLE output_feed_play_stretches ADD COLUMN rode_recording_id INTEGER')
    conn.commit()


def _m217_tv_settings(conn, cur):
    """player_devices.app_settings + app_settings_offer: what each ChannelBin TV is set to show and
    which settings its app has (app/player_settings.py, dev/changelog/2380). NULL until a TV says.
    Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(player_devices)').fetchall()}
    for column in ('app_settings', 'app_settings_offer'):
        if have and column not in have:
            cur.execute(f'ALTER TABLE player_devices ADD COLUMN {column} TEXT')
    conn.commit()


def _m216_tv_names_games(conn, cur):
    """output_categories.tv_name_games + tv_one_row: whether ChannelBin TV names a league category's
    rows after their games, and shows one row per game (output_arrangement.tv_games()). Both start
    on. Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(output_categories)').fetchall()}
    for column in ('tv_name_games', 'tv_one_row'):
        if have and column not in have:
            cur.execute(f'ALTER TABLE output_categories ADD COLUMN {column} BOOLEAN NOT NULL DEFAULT 1')
    conn.commit()


def _m212_event_channels_on(conn, cur):
    """No schema. "Use PPV, event and team channels" is off by default, and an install that used
    them before the switch existed keeps using them: only a database that is upgraded runs this,
    so the obligation is what tells the two apart (dev/changelog/2372)."""
    _register_backfill(conn, cur, _BF_EVENT_CHANNELS_ON)


def _m210_sports_results(conn, cur):
    """Results and tables for the Up next channels (app/sports_results.py, dev/changelog/2369). Nothing
    is backfilled: a stored game's score was never kept, and the worker asks for the last week's once
    the switch is on. Guarded, so the step re-runs from the top."""
    for table, column, ddl in (
            ('sports_events', 'home_score', 'ALTER TABLE sports_events ADD COLUMN home_score INTEGER'),
            ('sports_events', 'away_score', 'ALTER TABLE sports_events ADD COLUMN away_score INTEGER'),
            ('sports_events', 'race_result', 'ALTER TABLE sports_events ADD COLUMN race_result TEXT'),
            ('sports_events', 'result_tries',
             'ALTER TABLE sports_events ADD COLUMN result_tries INTEGER NOT NULL DEFAULT 0'),
            ('sports_events', 'result_next_at', 'ALTER TABLE sports_events ADD COLUMN result_next_at DATETIME'),
            ('sports_leagues', 'standings', 'ALTER TABLE sports_leagues ADD COLUMN standings TEXT'),
            ('sports_leagues', 'facts_next_at', 'ALTER TABLE sports_leagues ADD COLUMN facts_next_at DATETIME')):
        have = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if have and column not in have:
            cur.execute(ddl)
    conn.commit()


def _m209_guide_resolve_asks(conn, cur):
    """provider_channels.guide_resolve_asks (epg_sources.settle_owed_guides(),
    dev/changelog/2335): starts at 0 on every row, a channel owed a guide choice now
    included, since only a change of it is ever asked about. And the activity rows of
    lineups that are gone, which nothing can show (provider_lineups._delete_rows(),
    dev/changelog/2332). Re-runnable from the top."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
    if have and 'guide_resolve_asks' not in have:
        cur.execute('ALTER TABLE provider_channels '
                    'ADD COLUMN guide_resolve_asks INTEGER NOT NULL DEFAULT 0')
    if cur.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN "
                   "('provider_lineup_events', 'provider_lineups')").fetchone()[0] == 2:
        cur.execute('DELETE FROM provider_lineup_events WHERE lineup_id IS NOT NULL '
                    'AND lineup_id NOT IN (SELECT id FROM provider_lineups)')
    conn.commit()


def _m220_restart_notice(conn, cur):
    """player_messages.restart_notice: which messages are ChannelBin's own word that it is about to
    restart (app/player_messages.py, dev/changelog/2398). None of the ones there are."""
    if not _has_column(cur, 'player_messages', 'restart_notice'):
        cur.execute('ALTER TABLE player_messages ADD COLUMN restart_notice BOOLEAN NOT NULL DEFAULT 0')
    conn.commit()


def _m221_game_channel_marks(conn, cur):
    """game_channel_marks: the channels a person marked for one game, whose like go after its others
    (app/channel_likeness.py, dev/changelog/2425). Starts empty: an answer kept before it says nothing
    about the channels like it. CREATE ... IF NOT EXISTS, so the step re-runs from the top."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS game_channel_marks (
            id INTEGER NOT NULL PRIMARY KEY,
            event_id INTEGER NOT NULL,
            provider_channel_id INTEGER NOT NULL,
            channel_keys TEXT NOT NULL,
            avoid_id INTEGER,
            created_at DATETIME NOT NULL
        )""")
    cur.execute('CREATE INDEX IF NOT EXISTS ix_game_channel_marks_event ON game_channel_marks (event_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_game_channel_marks_avoid ON game_channel_marks (avoid_id)')
    conn.commit()


def _m222_event_categories(conn, cur):
    """event_categories: a person's answer on which categories are PPV, event or team channels, and
    the ones found by their guide (app/event_categories.py). Starts empty: every category reads as
    its name does until someone answers or a guide is counted. CREATE ... IF NOT EXISTS, so the
    step re-runs from the top."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS event_categories (
            id INTEGER NOT NULL PRIMARY KEY,
            category_name VARCHAR(255) NOT NULL,
            answer BOOLEAN,
            by_guide BOOLEAN NOT NULL DEFAULT 0,
            changes INTEGER NOT NULL DEFAULT 0,
            settled_changes INTEGER NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL,
            CONSTRAINT uq_event_category UNIQUE (category_name)
        )""")
    conn.commit()


def _m223_team_channel_matches(conn, cur):
    """The unique index for sports_matches of kind team_channel: one per game and provider channel
    (app/sports_match.py). No row of that kind exists before it."""
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_sports_matches_team ON sports_matches "
                "(event_id, provider_channel_id) WHERE kind = 'team_channel'")
    conn.commit()


def _m208_player_messages(conn, cur):
    """player_messages and player_message_tvs: what the owner sent to ChannelBin TVs and which have
    read it (app/player_messages.py, dev/changelog/2325). Both start empty. CREATE ... IF NOT
    EXISTS, so the step re-runs from the top."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS player_messages (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            sent_at DATETIME NOT NULL,
            expires_at DATETIME
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS player_message_tvs (
            message_id INTEGER NOT NULL,
            device_id INTEGER NOT NULL,
            read_at DATETIME,
            PRIMARY KEY (message_id, device_id),
            FOREIGN KEY(message_id) REFERENCES player_messages (id),
            FOREIGN KEY(device_id) REFERENCES player_devices (id)
        )""")
    cur.execute('CREATE INDEX IF NOT EXISTS ix_player_message_tvs_device_id ON player_message_tvs (device_id)')
    conn.commit()


def _m207_still_watching(conn, cur):
    """output_feed_logins.ask_after_minutes: how long a ChannelBin TV plays before it is asked "Are
    you still watching?", 4 hours for every login there is (dev/changelog/2323). Re-runnable from the
    top: the ADD COLUMN asks PRAGMA table_info first."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    if have and 'ask_after_minutes' not in have:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN ask_after_minutes INTEGER NOT NULL DEFAULT 240')
    conn.commit()


def _m228_player_stretch_readings(conn, cur):
    """player_stretch_readings: what a ChannelBin TV said it was drawing during each stretch of a
    play, kept to be measured (dev/changelog/2468). Starts empty. CREATE ... IF NOT EXISTS, so
    the step re-runs from the top."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS player_stretch_readings (
            id INTEGER NOT NULL PRIMARY KEY,
            play_id INTEGER NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            device_id INTEGER,
            facts TEXT NOT NULL DEFAULT '{}',
            readings TEXT NOT NULL
        )""")
    cur.execute('CREATE INDEX IF NOT EXISTS ix_player_stretch_readings_play '
                'ON player_stretch_readings (play_id)')
    conn.commit()


def _m229_lineup_heading_rule(conn, cur):
    """channel_hide_rules: the rule that hides a lineup's repeated headings, on an install that
    predates it (dev/changelog/2471). A fresh install gets the same rule from create_app()'s seed,
    and each runs once, so a rule the user deletes stays deleted.

    The obligation is registered first: a rule hides nothing until
    channel_hiding.apply_lineup_heading_rule() has run. Re-runnable from the top: a rule of this
    kind already there is left as it is."""
    if not cur.execute('PRAGMA table_info(channel_hide_rules)').fetchall():
        return
    _register_backfill(conn, cur, _BF_LINEUP_HEADING_RULE)
    if cur.execute("SELECT 1 FROM channel_hide_rules WHERE target = 'lineup_repeat'").fetchone():
        return
    # duplicated from app/lineup_headings.py::DEFAULT_LIMIT - a shipped step freezes its data
    cur.execute('INSERT INTO channel_hide_rules (account_id, target, pattern, enabled, created_at) '
                "VALUES (NULL, 'lineup_repeat', '20', 1, ?)", (_utc_stamp(),))
    log.info("Added the default hide rule for a lineup's repeated headings")


def _m224_login_can_rewind(conn, cur):
    """output_feed_logins.can_rewind: whether a ChannelBin TV on the login may pause and rewind
    live TV, yes for every login there is (dev/changelog/2453). Re-runnable from the top: the ADD
    COLUMN asks PRAGMA table_info first."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    if have and 'can_rewind' not in have:
        cur.execute('ALTER TABLE output_feed_logins ADD COLUMN can_rewind BOOLEAN NOT NULL DEFAULT 1')
    conn.commit()


def _m225_restart_resume(conn, cur):
    """What carries work on after a restart (app/restart_resume.py, dev/changelog/2459):
    on_demand_test_jobs.run_state, check_line.not_before, provider_lineups.refresh_started_at, and
    cut_off_in_row on EPG sources and lineups. No backfill: what an upgrade itself cut off was not
    written down. Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    for table, col, kind in (('on_demand_test_jobs', 'run_state', 'TEXT'),
                             ('check_line', 'not_before', 'DATETIME'),
                             ('epg_sources', 'cut_off_in_row', 'INTEGER NOT NULL DEFAULT 0'),
                             ('provider_lineups', 'refresh_started_at', 'DATETIME'),
                             ('provider_lineups', 'cut_off_in_row', 'INTEGER NOT NULL DEFAULT 0')):
        have = {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}
        if have and col not in have:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN {col} {kind}')
    conn.commit()


def _m226_own_categories(conn, cur):
    """The two tables behind a category of the owner's own on the IPTV output: what a person put in
    one (output_entries), and one row per channel it lists, whose id is a feed id an IPTV player
    caches, so both are AUTOINCREMENT (output_listings, DESIGN-collections.md D23, D24). Adds only:
    no category, item or feed id there is changes, and nothing is backfilled, since no category
    holds anything this way before this step. Re-runnable from the top: every statement is IF NOT
    EXISTS."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS output_entries (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL REFERENCES output_categories (id),
            provider_channel_id INTEGER,
            group_id INTEGER,
            collection_id INTEGER REFERENCES channel_collections (id),
            added_at DATETIME NOT NULL,
            CONSTRAINT uq_output_entry_provider_channel UNIQUE (category_id, provider_channel_id),
            CONSTRAINT uq_output_entry_group UNIQUE (category_id, group_id),
            CONSTRAINT uq_output_entry_collection UNIQUE (category_id, collection_id)
        );
        CREATE TABLE IF NOT EXISTS output_listings (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL REFERENCES output_categories (id),
            provider_channel_id INTEGER,
            group_id INTEGER,
            entry_id INTEGER REFERENCES output_entries (id),
            left_at DATETIME,
            reason VARCHAR(255),
            name VARCHAR(100),
            off_at DATETIME,
            created_at DATETIME NOT NULL,
            CONSTRAINT uq_output_listing_provider_channel UNIQUE (category_id, provider_channel_id),
            CONSTRAINT uq_output_listing_group UNIQUE (category_id, group_id)
        );
        CREATE INDEX IF NOT EXISTS ix_output_listings_provider_channel
            ON output_listings (provider_channel_id);
    """)
    conn.commit()


def _m227_own_category_bars(conn, cur):
    """The bar of a category of the owner's own (output_category_bars), and whether it holds a listed
    channel back (output_listings.held_state, held_reason, held_since) (DESIGN-collections.md D25,
    dev/changelog/2466). Both start empty, which is no bar and nothing held, so no category sends
    anything else after it. Re-runnable from the top: the table is IF NOT EXISTS and each ADD COLUMN
    asks PRAGMA table_info first."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS output_category_bars (
            category_id INTEGER NOT NULL PRIMARY KEY REFERENCES output_categories (id),
            bar_alive BOOLEAN NOT NULL DEFAULT 0,
            bar_min_score INTEGER,
            bar_min_height INTEGER
        )""")
    have = {r[1] for r in cur.execute('PRAGMA table_info(output_listings)').fetchall()}
    for col, kind in (('held_state', 'VARCHAR(16)'), ('held_reason', 'VARCHAR(255)'), ('held_since', 'DATETIME')):
        if have and col not in have:
            cur.execute(f'ALTER TABLE output_listings ADD COLUMN {col} {kind}')
    conn.commit()


def _m206_guest_logins(conn, cur):
    """output_feed_logins.is_guest, off for every login there is, so an upgrade takes nothing from
    a TV already paired; guest_move and guest_move_keep, what a guest's TVs may do about a bad
    channel, at the answers a login marked as a guest later starts with (dev/changelog/2322).
    No backfill. Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(output_feed_logins)').fetchall()}
    for col, kind in (('is_guest', 'BOOLEAN NOT NULL DEFAULT 0'),
                      ('guest_move', "VARCHAR(10) NOT NULL DEFAULT 'set'"),
                      ('guest_move_keep', "VARCHAR(10) NOT NULL DEFAULT 'game'")):
        if have and col not in have:
            cur.execute(f'ALTER TABLE output_feed_logins ADD COLUMN {col} {kind}')
    conn.commit()


def _m205_recordings_from_a_tv(conn, cur):
    """What recording from a ChannelBin TV stores (dev/changelog/2321):
    output_feed_logins.can_record and can_watch_recordings, both off for every row;
    recordings.made_by_login_id and made_by_device, NULL for every recording there is, which
    is true of them (none was made from a TV); player_devices.decoders, NULL until a TV says.
    No backfill. Re-runnable from the top: each ADD COLUMN asks PRAGMA table_info first."""
    def cols(table):
        return {r[1] for r in cur.execute(f'PRAGMA table_info({table})').fetchall()}

    have = cols('output_feed_logins')
    for col in ('can_record', 'can_watch_recordings'):
        if have and col not in have:
            cur.execute(f'ALTER TABLE output_feed_logins ADD COLUMN {col} BOOLEAN NOT NULL DEFAULT 0')
    have = cols('recordings')
    if have and 'made_by_login_id' not in have:
        cur.execute('ALTER TABLE recordings ADD COLUMN made_by_login_id INTEGER')
    if have and 'made_by_device' not in have:
        cur.execute('ALTER TABLE recordings ADD COLUMN made_by_device VARCHAR(100)')
    if have:
        cur.execute('CREATE INDEX IF NOT EXISTS ix_recordings_made_by_login_id '
                    'ON recordings (made_by_login_id)')
    have = cols('player_devices')
    if have and 'decoders' not in have:
        cur.execute('ALTER TABLE player_devices ADD COLUMN decoders TEXT')
    conn.commit()


def _m230_commercial_checks(conn, cur):
    """commercial_checks: what the commercial detector said of each second of a channel a ChannelBin
    TV was watching (dev/changelog/2476). Starts empty. CREATE ... IF NOT EXISTS, so the step
    re-runs from the top."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS commercial_checks (
            id INTEGER NOT NULL PRIMARY KEY,
            channel_id INTEGER,
            channel_name VARCHAR(255) NOT NULL DEFAULT '',
            account_id INTEGER,
            recording_id INTEGER,
            why VARCHAR(60) NOT NULL DEFAULT '',
            started_at DATETIME NOT NULL,
            saved_at DATETIME NOT NULL,
            ended_at DATETIME,
            ended_why TEXT,
            detector VARCHAR(60),
            seconds INTEGER NOT NULL DEFAULT 0,
            ad_seconds INTEGER NOT NULL DEFAULT 0,
            keyframe_seconds FLOAT,
            keyframe_longest FLOAT,
            programs TEXT NOT NULL DEFAULT '[]',
            answers TEXT NOT NULL,
            measures TEXT NOT NULL
        )""")
    cur.execute('CREATE INDEX IF NOT EXISTS ix_commercial_checks_started ON commercial_checks (started_at)')
    cur.execute('CREATE INDEX IF NOT EXISTS ix_commercial_checks_channel ON commercial_checks (channel_id)')
    conn.commit()


def _m203_epg_channel_offsets(conn, cur):
    """epg_channel_offsets: how far a person moved one source's listings for one channel
    (dev/changelog/2289). Starts empty."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS epg_channel_offsets (
            id INTEGER NOT NULL,
            provider_channel_id INTEGER NOT NULL,
            source_id INTEGER NOT NULL,
            minutes INTEGER NOT NULL,
            created_at DATETIME,
            updated_at DATETIME,
            PRIMARY KEY (id),
            CONSTRAINT uq_epg_channel_offset UNIQUE (provider_channel_id, source_id),
            FOREIGN KEY(source_id) REFERENCES epg_sources (id)
        )""")
    conn.commit()


def _m202_skip_checked(conn, cur):
    """health_check_profiles.skip_checked (app/check_skip.py), on_demand_test_jobs.last_run_note and
    channel_tests.run_kind (app/test_sources.py). All start empty: no profile skips anything until
    a person says so, and what ran an earlier test was never kept, so it is not guessed."""
    for table, column, kind in (('health_check_profiles', 'skip_checked', 'VARCHAR(16)'),
                                ('on_demand_test_jobs', 'last_run_note', 'TEXT'),
                                ('channel_tests', 'run_kind', 'VARCHAR(16)')):
        if column not in {r[1] for r in cur.execute(f'PRAGMA table_info({table})')}:
            cur.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')
    conn.commit()


def _m201_categories_on_collections(conn, cur):
    """A category on the IPTV output that a search fills becomes a channel collection put on
    the output (DESIGN-collections.md D5, 6, dev/changelog/2262). For each such category, in
    one transaction: a collection is made with the category's name and saved search, and the
    category's member rows, history lines and health check are pointed at it. No row is
    copied, so no member id changes: a member's id is a feed id an IPTV player has cached.
    Then the columns that named a category are removed, and the search and refresh columns
    leave output_dynamic_categories, which keeps the bar, the sort, which collection, and how
    the category is named. output_dynamic_members gains output_off_at (D20).

    What is left to do is read from the rows themselves: a settings row with no collection_id
    has not been moved, and a table is rebuilt only once no row of it names a category. Each
    category's move is one commit, so a crash leaves it moved or not, and the step re-runs
    from the top (dev/changelog/686)."""
    dyn_cols = {r[1] for r in cur.execute('PRAGMA table_info(output_dynamic_categories)').fetchall()}
    member_cols = {r[1] for r in cur.execute('PRAGMA table_info(output_dynamic_members)').fetchall()}
    if not dyn_cols or not member_cols:
        return
    if 'collection_id' not in dyn_cols:
        cur.execute('ALTER TABLE output_dynamic_categories ADD COLUMN collection_id INTEGER '
                    'REFERENCES channel_collections (id)')
    if 'name_follows' not in dyn_cols:
        cur.execute('ALTER TABLE output_dynamic_categories ADD COLUMN name_follows BOOLEAN NOT NULL DEFAULT 1')
    if 'output_off_at' not in member_cols:
        cur.execute('ALTER TABLE output_dynamic_members ADD COLUMN output_off_at DATETIME')
    conn.commit()

    if 'search_params' in dyn_cols and 'category_id' in member_cols:
        waiting = cur.execute(
            'SELECT d.id, d.category_id, d.search_params, d.refreshed_at, d.refresh_trigger, '
            'd.refresh_waiting, d.refresh_error, c.id, COALESCE(c.name, c.source_name), c.created_at, '
            'c.changed_at FROM output_dynamic_categories d '
            'LEFT JOIN output_categories c ON c.id = d.category_id '
            'WHERE d.collection_id IS NULL ORDER BY d.id').fetchall()
        for (dyn_id, category_id, params, refreshed_at, trigger, waiting_why, error, cat_id, name,
             created_at, changed_at) in waiting:
            if not conn.in_transaction:
                cur.execute('BEGIN')
            if cat_id is None:
                # Settings with no category row beside them: no page and no player could reach
                # them or what they held, so the settings row goes here and its rows go with
                # the strays below. Said out loud, since they are deleted.
                cur.execute('DELETE FROM output_dynamic_categories WHERE id = ?', (dyn_id,))
                conn.commit()
                log.warning('Migration 201: the settings of IPTV output category %s had no category '
                            'beside them and were deleted', category_id)
                continue
            taken = {r[0].lower() for r in cur.execute('SELECT name FROM channel_collections')}
            base = (name or 'Category').strip()[:255] or 'Category'
            coll_name, n = base, 1
            while coll_name.lower() in taken:
                n += 1
                suffix = ' (IPTV output)' if n == 2 else f' (IPTV output {n - 1})'
                coll_name = base[:255 - len(suffix)] + suffix
            now = datetime.utcnow().isoformat(sep=' ')
            # The column list is read from the table as it is (the file's header): create_all()
            # may have built it in a later model's shape, and a NOT NULL column that model
            # added, with no SQL default, is given an empty value so the step still runs.
            row = {'name': coll_name, 'search_params': params, 'refreshed_at': refreshed_at,
                   'refresh_trigger': trigger, 'refresh_waiting': waiting_why, 'refresh_error': error,
                   'created_at': created_at or now, 'changed_at': changed_at}
            info = cur.execute('PRAGMA table_info(channel_collections)').fetchall()
            for _cid, col, ctype, notnull, default, pk in info:
                if col not in row and notnull and default is None and not pk:
                    row[col] = '' if any(t in (ctype or '').upper() for t in ('CHAR', 'TEXT')) else 0
            cols = [c for c in row if c in {r[1] for r in info}]
            cur.execute(f"INSERT INTO channel_collections ({', '.join(cols)}) "
                        f"VALUES ({', '.join('?' for _ in cols)})", [row[c] for c in cols])
            coll_id = cur.lastrowid
            moved = {}
            for table, col in (('output_dynamic_members', 'category_id'),
                               ('output_category_changes', 'category_id'),
                               ('on_demand_test_jobs', 'output_category_id')):
                cur.execute(f'UPDATE {table} SET collection_id = ?, {col} = NULL WHERE {col} = ?',
                            (coll_id, category_id))
                moved[table] = cur.rowcount
            # Its name was the collection's from the start, so it follows a rename (D12).
            cur.execute('UPDATE output_dynamic_categories SET collection_id = ?, name_follows = ? '
                        'WHERE id = ?', (coll_id, 1 if coll_name == base else 0, dyn_id))
            conn.commit()
            log.info('Migration 201: the IPTV output category "%s" is built on the channel collection '
                     '"%s" now; %d channel(s), %d history line(s) and %d health check moved to it, '
                     'every channel id kept', base, coll_name, moved['output_dynamic_members'],
                     moved['output_category_changes'], moved['on_demand_test_jobs'])
        # A row that names a category with no settings belongs to nothing a page or a player
        # can reach. Said out loud, since it is deleted.
        for table, col in (('output_dynamic_members', 'category_id'), ('output_category_changes', 'category_id')):
            stray = cur.execute(f'SELECT COUNT(*) FROM {table} WHERE collection_id IS NULL').fetchone()[0]
            if stray:
                if table == 'output_category_changes':
                    cur.execute('DELETE FROM output_category_change_rows WHERE change_id IN '
                                f'(SELECT id FROM {table} WHERE collection_id IS NULL)')
                cur.execute(f'DELETE FROM {table} WHERE collection_id IS NULL')
                log.warning('Migration 201: %d row(s) of %s named a category that has no settings and '
                            'were deleted', stray, table)
        cur.execute('DELETE FROM on_demand_test_jobs WHERE output_category_id IS NOT NULL AND id NOT IN '
                    '(SELECT job_id FROM channel_tests WHERE job_id IS NOT NULL)')
        cur.execute('UPDATE on_demand_test_jobs SET output_category_id = NULL WHERE output_category_id IS NOT NULL')
        conn.commit()

    # The two indexes on the columns about to go, named here so a reader, and the index parity
    # test, can see where each ends; the rebuild would not carry them either.
    cur.execute('DROP INDEX IF EXISTS uq_on_demand_test_jobs_output_category')
    cur.execute('DROP INDEX IF EXISTS ix_output_category_changes_category_at')
    conn.commit()
    for table, ddl, gone in _CATEGORY_OWNER_TABLES_201:
        _rebuild_without_201(conn, cur, table, ddl, gone)

    dyn_cols = {r[1] for r in cur.execute('PRAGMA table_info(output_dynamic_categories)').fetchall()}
    unmoved = cur.execute('SELECT COUNT(*) FROM output_dynamic_categories WHERE collection_id IS NULL').fetchone()[0]
    if unmoved:
        raise RuntimeError(f'Migration 201: {unmoved} IPTV output category settings row(s) have no '
                           'channel collection; the search columns were left in place')
    for col, drop in (('search_params', 'ALTER TABLE output_dynamic_categories DROP COLUMN search_params'),
                      ('refreshed_at', 'ALTER TABLE output_dynamic_categories DROP COLUMN refreshed_at'),
                      ('refresh_trigger', 'ALTER TABLE output_dynamic_categories DROP COLUMN refresh_trigger'),
                      ('refresh_waiting', 'ALTER TABLE output_dynamic_categories DROP COLUMN refresh_waiting'),
                      ('refresh_error', 'ALTER TABLE output_dynamic_categories DROP COLUMN refresh_error')):
        if col in dyn_cols:
            cur.execute(drop)
    cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_output_dynamic_categories_collection '
                'ON output_dynamic_categories (collection_id)')
    conn.commit()


def _m189_sports_sources(conn, cur):
    """An outside source's copy of a followed league's games beside TheSportsDB's (ESPN first,
    DESIGN-sports-data.md 19, dev/changelog/2066): its games, its teams, its own queue and its own
    pace, and the league's switch for it. New tables and a column with a default, nothing
    backfilled, so every statement is guarded and the step re-runs from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS sports_source_games (
            id INTEGER NOT NULL,
            source VARCHAR(16) NOT NULL,
            source_id VARCHAR(32) NOT NULL,
            league_id INTEGER NOT NULL,
            session VARCHAR(32) DEFAULT '' NOT NULL,
            start_at DATETIME NOT NULL,
            name VARCHAR(255) NOT NULL,
            home_team_id VARCHAR(32),
            away_team_id VARCHAR(32),
            home_name VARCHAR(255),
            away_name VARCHAR(255),
            venue VARCHAR(255),
            city VARCHAR(255),
            state VARCHAR(16) NOT NULL,
            state_seen_at DATETIME NOT NULL,
            raw_status VARCHAR(64),
            networks TEXT DEFAULT '[]' NOT NULL,
            season_kind VARCHAR(16),
            first_seen DATETIME NOT NULL,
            last_seen DATETIME NOT NULL,
            listed_by VARCHAR(64),
            missing_since DATETIME,
            tsdb_event_id INTEGER,
            tie_kind VARCHAR(16),
            tie_reason TEXT,
            PRIMARY KEY (id),
            CONSTRAINT uq_sports_source_games_id UNIQUE (source, source_id, session),
            FOREIGN KEY(league_id) REFERENCES sports_leagues (id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ix_sports_source_games_tie ON sports_source_games
            (source, tsdb_event_id) WHERE tsdb_event_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_sports_source_games_league_start ON sports_source_games
            (league_id, start_at);
        CREATE TABLE IF NOT EXISTS sports_source_teams (
            id INTEGER NOT NULL,
            source VARCHAR(16) NOT NULL,
            league_id INTEGER NOT NULL,
            source_team_id VARCHAR(32) NOT NULL,
            names TEXT DEFAULT '[]' NOT NULL,
            tsdb_team_id INTEGER,
            learned_from TEXT,
            PRIMARY KEY (id),
            CONSTRAINT uq_sports_source_teams_id UNIQUE (source, league_id, source_team_id),
            FOREIGN KEY(league_id) REFERENCES sports_leagues (id)
        );
        CREATE TABLE IF NOT EXISTS sports_source_fetches (
            id INTEGER NOT NULL,
            source VARCHAR(16) NOT NULL,
            target VARCHAR(64) NOT NULL,
            kind VARCHAR(16) NOT NULL,
            league_id INTEGER NOT NULL,
            next_due_at DATETIME,
            last_at DATETIME,
            outcome VARCHAR(16),
            reason TEXT,
            row_count INTEGER,
            dropped_count INTEGER DEFAULT 0 NOT NULL,
            failing_since DATETIME,
            PRIMARY KEY (id),
            UNIQUE (target),
            FOREIGN KEY(league_id) REFERENCES sports_leagues (id)
        );
        CREATE INDEX IF NOT EXISTS ix_sports_source_fetches_next_due_at ON sports_source_fetches (next_due_at);
        CREATE INDEX IF NOT EXISTS ix_sports_source_fetches_league_id ON sports_source_fetches (league_id);
        CREATE TABLE IF NOT EXISTS sports_source_state (
            id INTEGER NOT NULL,
            source VARCHAR(16) NOT NULL,
            next_call_at DATETIME,
            last_call_at DATETIME,
            backoff_seconds INTEGER DEFAULT 0 NOT NULL,
            clean_calls INTEGER DEFAULT 0 NOT NULL,
            refusals INTEGER DEFAULT 0 NOT NULL,
            paused_until DATETIME,
            pause_seconds INTEGER DEFAULT 0 NOT NULL,
            refused_since DATETIME,
            refused_reason TEXT,
            changed_at DATETIME,
            changed_note TEXT,
            planned_at DATETIME,
            PRIMARY KEY (id),
            UNIQUE (source)
        );
    """)
    if (cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sports_leagues'").fetchone()
            and not _has_column(cur, 'sports_leagues', 'espn_enabled')):
        cur.execute('ALTER TABLE sports_leagues ADD COLUMN espn_enabled BOOLEAN NOT NULL DEFAULT 1')
    conn.commit()


#: Statuses in which a recording still needs its channel row, as they stood at migration
#: 193 (database.CHANNEL_NEEDING_STATUSES): its link, its segments' and its rule pick's are
#: left alone.
_M193_LIVE = "('SCHEDULED', 'IN_PROGRESS', 'PAUSED', 'RETRYING', 'CONCATENATING', 'ANALYZING')"

#: (table, what happens to a row naming a channels.id no row has, an extra condition).
_M193_REPAIRS = (
    ('recordings', 'null', f'status NOT IN {_M193_LIVE}'),
    ('recording_segments', 'null',
     f'recording_id NOT IN (SELECT id FROM recordings WHERE status IN {_M193_LIVE})'),
    ('channel_group_events', 'null', None),
    ('rule_matches', 'null',
     f'(recording_id IS NULL OR recording_id NOT IN '
     f'(SELECT id FROM recordings WHERE status IN {_M193_LIVE}))'),
    ('output_feed_plays', 'null', None),
    ('output_feed_play_stretches', 'null', None),
    ('epg_scan_schedule_channels', 'delete', None),
)


def _m195_source_game_bowl(conn, cur):
    """sports_source_games.bowl: the bowl a source names for a game (dev/changelog/2221). Empty
    until the source's next answer for the game's day fills it. Guarded, so the step re-runs."""
    if not cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sports_source_games'").fetchone():
        return
    if not _has_column(cur, 'sports_source_games', 'bowl'):
        cur.execute('ALTER TABLE sports_source_games ADD COLUMN bowl VARCHAR(255)')
    conn.commit()


def _m194_tests_not_counted(conn, cur):
    """channel_tests.not_counted + not_counted_event_id: a test kept out of the health score
    from the start, and the game it came before (dev/changelog/2203). Which tests on record
    were such failures is asked of models that do not exist here, so the step registers that
    question as an obligation, first, and event_channels.backfill_outside_game() answers it
    once, from create_app(). Guarded, so the step re-runs from the top."""
    if not cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_tests'").fetchone():
        return
    _register_backfill(conn, cur, _BF_BEFORE_GAME_TESTS)
    for name, ddl in (('not_counted', 'VARCHAR(16)'), ('not_counted_event_id', 'INTEGER')):
        if not _has_column(cur, 'channel_tests', name):
            cur.execute(f'ALTER TABLE channel_tests ADD COLUMN {name} {ddl}')
    conn.commit()


def _m193_rows_naming_gone_channels(conn, cur):
    """History rows that still name a channels.id no channel has (dev/changelog/2147). A
    channel's delete has cleared its id from these columns since dev/changelog/1569 and
    1594 (database.detach_channel_references()); rows written before them kept it, and
    channels.id is re-issued, so such a row reads as the next channel given that id. Each
    column loses the id where no channels row holds it, by the rule the delete itself
    applies: a link is set NULL and the row keeps its own text, a similarity-scan row is
    deleted, and a recording still to finish, its segments and its rule pick are left. An
    id that was already re-issued cannot be told from a true link and stays.

    Every statement asks the tables as they are, so the step re-runs from the top; what it
    changed is logged per table."""
    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'channels' not in tables:
        return
    for table, action, extra in _M193_REPAIRS:
        if table not in tables or not _has_column(cur, table, 'channel_id'):
            continue
        where = ('channel_id IS NOT NULL AND channel_id NOT IN (SELECT id FROM channels)'
                 + (f' AND {extra}' if extra else ''))
        if action == 'delete':
            cur.execute(f'DELETE FROM {table} WHERE {where}')
        else:
            cur.execute(f'UPDATE {table} SET channel_id = NULL WHERE {where}')
        if cur.rowcount:
            log.info('Migration 193: %d row(s) of %s named a channel that no longer exists; %s',
                     cur.rowcount, table,
                     'deleted' if action == 'delete' else 'the link was cleared and the row kept')
    conn.commit()


def _m192_channel_catchup(conn, cur):
    """channels.catchup + catchup_days: what each account's feed says about the channel's
    archive of past programs (app/catchup.py, dev/changelog/2121). Two nullable columns and
    nothing backfilled, since the feed's answer was never kept: the next sync of each account
    writes them. Guarded, so the step re-runs from the top."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if not have:
        return
    for name, ddl in (('catchup', 'BOOLEAN'), ('catchup_days', 'INTEGER')):
        if name not in have:
            cur.execute(f'ALTER TABLE channels ADD COLUMN {name} {ddl}')
    conn.commit()


def _m191_sports_found_by(conn, cur):
    """How each sports game was first found (DESIGN-sports-data.md 19.13, dev/changelog/2082): two
    nullable columns, nothing backfilled, since how a stored game was found was never recorded and is
    not guessed. Guarded, so the step re-runs from the top."""
    columns = (
        ('found_by', 'ALTER TABLE sports_events ADD COLUMN found_by VARCHAR(16)'),
        ('found_via', 'ALTER TABLE sports_events ADD COLUMN found_via VARCHAR(96)'),
    )
    if cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sports_events'").fetchone():
        for column, statement in columns:
            if not _has_column(cur, 'sports_events', column):
                cur.execute(statement)
    conn.commit()


def _m190_espn_kept_on(conn, cur):
    """A game ESPN says is still on keeps recording (DESIGN-sports-data.md 19.12, dev/changelog/2081):
    what ESPN's tied game says copied onto sports_events, when each source game was seen under way,
    the live mark on a queue row, and two add-only tables kept for a month's review, each game's
    outcome and each day's call count. New tables and nullable or defaulted columns, nothing
    backfilled, so every statement is guarded and the step re-runs from the top."""
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS sports_source_outcomes (
            id INTEGER NOT NULL,
            source VARCHAR(16) NOT NULL,
            source_id VARCHAR(32) NOT NULL,
            session VARCHAR(32) DEFAULT '' NOT NULL,
            league_id INTEGER NOT NULL,
            outcome VARCHAR(16) NOT NULL,
            written_at DATETIME NOT NULL,
            tsdb_event_id INTEGER,
            source_start DATETIME NOT NULL,
            tsdb_start DATETIME,
            guide_start DATETIME,
            listing_end DATETIME,
            on_first_seen DATETIME,
            on_last_seen DATETIME,
            seen_before DATETIME,
            over_seen DATETIME NOT NULL,
            on_until DATETIME,
            recorded BOOLEAN DEFAULT 0 NOT NULL,
            carried BOOLEAN DEFAULT 0 NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_sports_source_outcomes_game UNIQUE (source, source_id, session, outcome)
        );
        CREATE TABLE IF NOT EXISTS sports_source_call_days (
            id INTEGER NOT NULL,
            source VARCHAR(16) NOT NULL,
            day DATE NOT NULL,
            kind VARCHAR(16) NOT NULL,
            calls INTEGER DEFAULT 0 NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_sports_source_call_days UNIQUE (source, day, kind)
        );
    """)
    columns = (
        ('sports_events', 'espn_on_seen_at', 'ALTER TABLE sports_events ADD COLUMN espn_on_seen_at DATETIME'),
        ('sports_events', 'espn_on_until', 'ALTER TABLE sports_events ADD COLUMN espn_on_until DATETIME'),
        ('sports_events', 'espn_called_off', 'ALTER TABLE sports_events ADD COLUMN espn_called_off VARCHAR(16)'),
        ('sports_events', 'espn_called_off_at', 'ALTER TABLE sports_events ADD COLUMN espn_called_off_at DATETIME'),
        ('sports_source_games', 'on_first_seen', 'ALTER TABLE sports_source_games ADD COLUMN on_first_seen DATETIME'),
        ('sports_source_games', 'on_last_seen', 'ALTER TABLE sports_source_games ADD COLUMN on_last_seen DATETIME'),
        ('sports_source_fetches', 'live_due',
         'ALTER TABLE sports_source_fetches ADD COLUMN live_due BOOLEAN NOT NULL DEFAULT 0'),
    )
    for table, column, statement in columns:
        if (cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                and not _has_column(cur, table, column)):
            cur.execute(statement)
    conn.commit()


def _m188_standing_index_lineups(conn, cur):
    """channels: ix_channels_standing also holds lineup_place, stream_carried and
    provider_channel_id, the columns the standing breakdown reads once an owner has a
    lineup, so it covers the breakdown again (dev/changelog/2056).

    Asked of the index's own SQL, as migration 88 does, so a re-run does not rebuild it."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
    if not {'lineup_place', 'stream_carried', 'provider_channel_id'} <= have:
        return
    standing = cur.execute("SELECT sql FROM sqlite_master WHERE type = 'index' "
                           "AND name = 'ix_channels_standing'").fetchone()
    if standing is None or 'stream_carried' not in (standing[0] or ''):
        cur.execute('DROP INDEX IF EXISTS ix_channels_standing')
        cur.execute('CREATE INDEX ix_channels_standing ON channels '
                    '(hidden, in_guide, url_normalizable, account_id, health_score, '
                    'is_duplicate_loser, lineup_place, stream_carried, provider_channel_id)')
    conn.commit()


def _m186_show_uncarried(conn, cur):
    """providers.hide_uncarried becomes providers.show_uncarried, each value turned around, so
    the column reads the way its setting does on screen ("Show channels not on your
    accounts", off by default; dev/changelog/2051). The step is gated on the old column, its
    source, which goes last: while hide_uncarried is there the new column is recomputed from
    it whole, so a run stopped after the new column went in (an ADD COLUMN commits on its own)
    is finished from the top by the next."""
    have = {r[1] for r in cur.execute('PRAGMA table_info(providers)').fetchall()}
    if 'hide_uncarried' not in have:
        return
    if 'show_uncarried' in have:
        log.warning('Migration 186 resumed: providers.show_uncarried is there beside '
                    'hide_uncarried, so it is recomputed from hide_uncarried again')
    else:
        cur.execute('ALTER TABLE providers ADD COLUMN show_uncarried BOOLEAN NOT NULL DEFAULT 0')
    cur.execute('UPDATE providers SET show_uncarried = CASE WHEN hide_uncarried THEN 0 ELSE 1 END')
    cur.execute('ALTER TABLE providers DROP COLUMN hide_uncarried')
    conn.commit()


_ACCOUNT_STAT_DAYS_187_DDL = """CREATE TABLE account_stat_days_m187 (
    id INTEGER NOT NULL,
    account_id INTEGER,
    lineup_id INTEGER,
    day VARCHAR(10) NOT NULL,
    capture_seconds FLOAT NOT NULL DEFAULT 0,
    segments INTEGER NOT NULL DEFAULT 0,
    recordings INTEGER NOT NULL DEFAULT 0,
    stalls INTEGER NOT NULL DEFAULT 0,
    checks_passed INTEGER NOT NULL DEFAULT 0,
    checks_failed INTEGER NOT NULL DEFAULT 0,
    failovers_away INTEGER NOT NULL DEFAULT 0,
    output_seconds FLOAT NOT NULL DEFAULT 0,
    PRIMARY KEY (id),
    CONSTRAINT uq_account_stat_day UNIQUE (account_id, day),
    CONSTRAINT uq_account_stat_lineup_day UNIQUE (lineup_id, day),
    CONSTRAINT ck_account_stat_days_one_owner CHECK ((account_id IS NULL) != (lineup_id IS NULL)),
    FOREIGN KEY(account_id) REFERENCES accounts (id)
)"""


def _m187_list_accounts(conn, cur):
    """An account that is really a curated list becomes a lineup (DESIGN-provider-lineups.md
    9, dev/changelog/2053): where a conversion's phase and report are kept, a usage day that can
    be a lineup's, and the failover observation's counted_on_lineup_id beside the one segments,
    checks and stretches have. Which accounts convert is asked of models that do not exist
    here, so the step registers that question as an obligation, first, and
    lineup_conversion.find_at_upgrade() answers it once, from create_app(). Every statement is
    guarded, so the step is re-runnable from the top."""
    if cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'").fetchone():
        _register_backfill(conn, cur, _BF_LIST_ACCOUNTS)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lineup_conversions (
            id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
            account_id INTEGER NOT NULL,
            account_name VARCHAR(255) NOT NULL,
            provider_id INTEGER NOT NULL,
            lineup_id INTEGER,
            started_by VARCHAR(16) NOT NULL,
            phase VARCHAR(16) NOT NULL,
            waiting_on TEXT,
            last_error TEXT,
            report TEXT,
            created_at DATETIME NOT NULL,
            started_at DATETIME,
            finished_at DATETIME,
            UNIQUE (account_id)
        )""")
    cur.execute('CREATE INDEX IF NOT EXISTS ix_lineup_conversions_lineup_id '
                'ON lineup_conversions (lineup_id)')
    conn.commit()
    if (cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_events'")
            .fetchone() and not _has_column(cur, 'channel_events', 'counted_on_lineup_id')):
        cur.execute('ALTER TABLE channel_events ADD COLUMN counted_on_lineup_id INTEGER')
    if (cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND "
                    "name='account_stat_days'").fetchone()
            and not _has_column(cur, 'account_stat_days', 'lineup_id')):
        cur.execute('DROP TABLE IF EXISTS account_stat_days_m187')
        copied, _carried = _rebuild_table(conn, cur, 'account_stat_days',
                                          _ACCOUNT_STAT_DAYS_187_DDL, 'account_stat_days_m187')
        log.info('Migration 187: account_stat_days rebuilt (%d day(s)) so a day can be a '
                 'lineup\'s', copied)
    conn.commit()


def _m199_guide_check_owns_itself(conn, cur):
    """The TV Guide's health check stops being a channel group with no members
    (dev/changelog/2259): its job, the one with on_demand_test_jobs.is_system set, points at
    no group, the group is deleted and channel_groups.is_system goes with it. The job row is
    kept, so its schedule, its tests (channel_tests.job_id) and its run history
    (job_runs.job_id 'od_job_<id>') are untouched.

    One transaction, opened here so the DROP COLUMN is inside it: a run stopped anywhere
    leaves the group, the link and the column all as they were, and the step is done again
    from the top. The column is therefore the record that the step ran, not a side effect of
    half of it."""
    if not _has_column(cur, 'channel_groups', 'is_system'):
        return
    if not conn.in_transaction:
        cur.execute('BEGIN IMMEDIATE')
    groups = cur.execute('SELECT id, name FROM channel_groups WHERE is_system = 1').fetchall()
    for gid, name in groups:
        # The page was headed by the group's name, which its rename route never refused.
        cur.execute('UPDATE on_demand_test_jobs SET name = ?, group_id = NULL '
                    'WHERE is_system = 1 AND group_id = ?', (name, gid))
        for table in ('channel_group_events', 'channel_group_members'):
            cur.execute(f'DELETE FROM {table} WHERE group_id = ?', (gid,))
        cur.execute('DELETE FROM channel_groups WHERE id = ?', (gid,))
    cur.execute('ALTER TABLE channel_groups DROP COLUMN is_system')
    conn.commit()
    if groups:
        log.info('Migration 199: the TV Guide health check belongs to the TV Guide now, and the '
                 'channel group that stood in for it is gone')


SCHEMA_MIGRATIONS = [
    (1,'baseline: pre-versioning additive migrations + backfills', _m001_baseline),
    (2, 'recordings: program_title/program_sub_title snapshot columns + backfill', _m002_program_title),
    (3, 'channels/recordings: group_id columns for manual channel grouping', _m003_channel_group_columns),
    (4, 'unify guide health checks: system on-demand job row + guide-test backfill', _m004_unify_guide_health_checks),
    (5, 'channel_groups: group-as-a-whole health_score columns', _m005_channel_group_health),
    (6, 'channel groups: format lock + member disable state', _m006_group_format_and_disable),
    (7, 'recording_profiles: per-profile retention_days override', _m007_profile_retention),
    (8, 'recording_segments: capture-time probe columns (resolution/fps/audio)', _m008_segment_probe_columns),
    (9, 'channel_groups: kind + is_system (groups unification 1/4, additive)', _m009_group_kind_columns),
    (10, 'channels: membership backfill + drop legacy group columns (groups unification 2/4)',
     _m010_membership_backfill_and_drop),
    (11, 'on_demand_test_jobs: attach to groups + drop JSON channel lists (groups unification 3/4)',
     _m011_jobs_attach_to_groups),
    (12, 'channel_tests/recording_profiles: pre-recording health check columns',
     _m012_prerecord_checks),
    (13, 'channels: first_seen_at/last_seen_at lifecycle tracking columns + backfill',
     _m013_channel_lifecycle),
    (14, 'accounts: url_normalization boolean -> mode string (disabled/mpegts/mpegts_live/hls)',
     _m014_url_normalization_mode),
    (15, 'channel_tests: stream quality profile columns (codec/pix_fmt/interlaced/vfr/gaps)',
     _m015_channel_test_quality_profile),
    (16, 'recordings: supervised-conversion monitor state (attempts + progress snapshot)',
     _m016_conversion_progress),
    (17, 'epg_entries: composite index on (channel_id, stop_time) for /channels/epg',
     _m017_epg_composite_index),
    (18, 'accounts: sync_interval_hours/sync_enabled/max_connections (folded from scheduler.py _migrate_db)',
     _m018_account_sync_columns),
    (19, 'accounts: constructed_stream_url_count cache column', _m019_account_constructed_url_count),
    (20, 'recordings/recording_segments: seek-scan timeline stats + stream format profile',
     _m020_recording_diagnostics_and_format),
    (21, 'FTS5 trigram search indexes: ch_fts, chan_prog + chan_prog_fts, and the first build',
     _m021_search_indexes),
    (22, 'search_index_state: source_watermark staleness column + a rebuild that records it',
     _m022_search_index_watermark),
    (23, 'chan_prog/chan_prog_fts: program description column + chunked rebuild',
     _m023_chan_prog_description),
    (24, 'channels: url_normalizable column + the channel-search facet indexes',
     _m024_channel_search_support),
    (25, 'epg_entries: composite (start_time, stop_time) for the airing grain first page',
     _m025_epg_start_stop_index),
    (26, 'channels: consecutive_test_failures streak column + backfill', _m026_channel_failure_streak),
    (27, 'account_sync_logs: channels_added/channels_removed breakdown columns', _m027_sync_log_added_removed),
    (28, 'recordings/recording_segments: near-empty segment detection + capture-quality breakdown', _m028_near_empty_and_capture_quality),
    (29, 'on_demand_test_jobs: maintenance-window dispatch columns (recur_use_window/last_full_run_at/window_skip_until)',
     _m029_check_window_columns),
    (30, 'channel_groups: cloned_from_group_id/cloned_from_name clone-provenance note',
     _m030_group_clone_provenance),
    (31, 'accounts: provider_* columns capturing the Xtream auth response (exp_date/is_trial/'
     'max_connections/active_cons/status/allowed_output_formats/stream_origin)',
     _m031_account_provider_info),
    (32, 'recording_segments: channel_id (which member channel captured each segment) + backfill',
     _m032_segment_channel_id),
    (33, 'accounts: xtream_debug_override, a per-account dump/replay debug toggle',
     _m033_account_xtream_debug_override),
    (34, 'channel_tests: multi-track detection (video_track_count/audio_track_count/extra_tracks)',
     _m034_channel_test_multi_track),
    (35, 'recordings: dead-stream fast-fail retry budget (dead_stream_retry_count/next_retry_at)',
     _m035_dead_stream_retry),
    (36, 'epg_entries: duration_minutes VIRTUAL generated column + index for the program-length '
     'filter', _m036_epg_duration_column),
    (37, 'channels: logo_cache_path/logo_cache_source_url for local logo caching',
     _m037_channel_logo_cache),
    (38, 'channels: search_text_updated_at + index, the channels search index watermark',
     _m038_channel_search_text_watermark),
    (39, 'drop six single-column indexes that a wider index or UNIQUE constraint already covers',
     _m039_drop_prefix_redundant_indexes),
    (40, 'channels: expression index on (lower(name), id) for the default channel-grain sort',
     _m040_channel_lower_name_index),
    (41, 'channel groups: the unified model - refuses an existing database, no upgrade path',
     _m041_channel_group_model_requires_fresh_db),
    (42, 'channel_groups: muted_warnings, the per-group hidden-banner set',
     _m042_group_muted_warnings),
    (43, 'channels: hidden/hidden_override/hidden_reason/hidden_deferred + the hidden index',
     _m043_channel_hidden_state),
    (44, 'channel_hide_rules: blanket GLOB rules over category and channel name',
     _m044_channel_hide_rules),
    (45, 'channels: drop ix_channels_hidden and ix_channels_test_enabled, unused by any query',
     _m045_drop_channels_hidden_index),
    (46, 'accounts: hidden_channel_count cache column + backfill',
     _m046_account_hidden_channel_count),
    (47, 'drop the channel-scoped CHANNEL_GROUP_FORMAT_* events + GROUP_FORMAT_MISMATCH '
     'alerts; the state is per-membership now', _m047_drop_channel_scoped_format_events),
    (48, 'channels: ix_channels_standing, the standing breakdown\'s covering index',
     _m048_channel_standing_index),
    (49, 'recording_profiles: stall_move_count/stall_move_window_minutes, the per-profile '
     'stall-rate demotion trigger', _m049_profile_stall_move_trigger),
    (50, 'channel_health_exclusions: observations a user has taken out of a channel\'s '
     'health score', _m050_channel_health_exclusions),
    (51, 'account_sync_logs: skipped_malformed_urls/skipped_duplicate_stream_ids + a backfill '
     'from the alert titles that carried them', _m051_sync_log_skip_counts),
    (52, 'dismiss open alerts of the twelve types nothing raises any more, so the counter '
     'starts honest', _m052_dismiss_retired_alert_type_rows),
    (53, 'alerts + channel_tests: unlink the rows still naming a recording they cannot be '
     'about, whose id SQLite has since re-issued to another recording',
     _m053_unlink_stale_recording_references),
    (54, 'remove the one-time TV Guide retarget announcement: its alert row, and the '
     'user_prefs flag that gated a startup hook that no longer exists',
     _m054_drop_guide_check_retarget_announcement),
    (55, 'recordings: rebuild with AUTOINCREMENT so a deleted recording id is never '
     're-issued to the next recording created',
     _m055_recordings_autoincrement),
    (56, 'recording_segments: content_duration_seconds, the segment\'s own content length '
     'measured at concat time', _m056_segment_content_duration),
    (57, 'recordings: analysis_completed_at, the recorded fact that the post-capture '
     'analysis phase finished + repair obligation for the health scores a repeated '
     'analysis double-counted', _m057_analysis_completion_stamp),
    (58, 'recordings: postprocess_waiting_since, the recorded fact that post-processing is '
     'parked waiting on another recording', _m058_postprocess_waiting_stamp),
    (59, 'recordings: postprocess_waiting_on_name/_state, who that park is waiting on and '
     'what it is doing', _m059_postprocess_waiting_blocker),
    (60, 'recordings: conversion_parts_done/_source_covered_seconds/_source_complete/'
     '_parts_signature, the recorded checkpoint a killed re-encode resumes from',
     _m060_conversion_parts_checkpoint),
    (61, 'recording_segments: excluded_reason + the recordings rollups '
     'discarded_segment_count/discarded_seconds, for a captured segment kept out of the '
     'final file because the provider served its placeholder clip',
     _m061_segment_exclusion),
    (62, 'recordings: fast_delivery_segment_count/fast_delivery_seconds, the rollup of '
     'joined segments whose video arrived faster than the clock',
     _m062_fast_delivery_rollup),
    (63, 'channels: pace_realtime, the per-channel override of ffmpeg.pace_realtime',
     _m063_channel_pace_realtime),
    (64, 'account_stat_days/account_stat_state: the per-account per-day usage ledger',
     _m064_account_stat_ledger),
    (65, 'channels: ix_channels_account_epg, the Accounts list\'s EPG coverage count',
     _m065_channel_account_epg_index),
    (66, 'recordings: cancel_reason, why a row is ABORTED - what the cancel left on disk, '
     'which the CANCELLED strip claimed was nothing', _m066_recording_cancel_reason),
    (67, 'recordings: metadata_description/_category/_rating + metadata_locked - the '
     'program\'s synopsis, genre and rating, which live only on the epg_entries row that '
     'gets pruned a day after it airs', _m067_recording_metadata_snapshot),
    (68, 'recording_profiles: metadata_sidecar_enabled, the per-profile override of '
     'whether a finished recording gets the .nfo and poster that describe it to a media '
     'server', _m068_profile_metadata_sidecar),
    (69, 'recordings: metadata_title + metadata_sidecar_enabled - the written title when '
     'the user overrides it, and the per-recording half of the sidecar on/off gate',
     _m069_recording_metadata_edit),
    (70, 'recording_profiles: poster_file + poster_width + poster_height - the poster '
     'image a profile pins for every recording made under it', _m070_profile_poster),
    (71, 'one health check per group: retire the health_check_only strategy, mint a check '
     'for every group without one, merge extras, UNIQUE on on_demand_test_jobs.group_id',
     _m071_one_check_per_group),
    (72, 'EPG sources: epg_sources + subscriptions + directory + alternates + user keys, '
     'epg_entries.source_id, channels.epg_source_id/_override_id, and every account\'s EPG '
     'turned into a source', _m072_epg_sources),
    (73, 'epg_sources.refresh_started_at - a source refresh in flight, for the restart guard',
     _m073_epg_source_refreshing),
    (74, 'epg_source_channels: upcoming_titles for the name-match review page',
     _m074_epg_directory_upcoming),
    (75, 'channel_groups: guide_listings_channel_id, the member a group\'s guide row takes '
     'its listings from when the user pins one', _m075_group_guide_listings),
    (76, 'channel_groups: default_profile_id, the recording profile a group\'s guide row '
     'pre-selects in the record modal', _m076_group_default_profile),
    (77, 'channel_tests: AUTOINCREMENT, so a deleted test id is never re-issued',
     _m077_channel_tests_autoincrement),
    (78, 'channel_events: AUTOINCREMENT, so a deleted event id is never re-issued',
     _m078_channel_events_autoincrement),
    (79, 'recording_events: CONCATENATION_DONE/CONVERSION_DONE rows that recorded a failure '
     'or a cancel move to CONCATENATION_FAILED/CONVERSION_FAILED/CONVERSION_CANCELLED',
     _m079_postcapture_outcome_event_types),
    (80, 'recordings: start_deferred_since/_for, when a held start began waiting and what '
     'for', _m080_start_deferred),
    (81, 'account_blocks: time windows the user keeps ChannelBin off an account',
     _m081_account_blocks),
    (82, 'channels: screenshot_captured_at, when "Capture screenshot" last saved a frame',
     _m082_channel_screenshot_captured_at),
    (83, 'recording_profiles: filename_tags_remove/_replace, a profile\'s own tag cleanup '
     'saved with its template', _m083_profile_filename_cleanup),
    (84, 'account_hosts: the host names a reseller handed out for one account, one active, '
     'rolled when the active one stops resolving', _m084_account_hosts),
    (85, 'logins + account_logins: the username/passwords an account holds, each with its '
     'own seats, a capture launched with the one it took a seat on', _m085_logins),
    (86, 'providers + accounts.provider_id: the user\'s label for accounts that reach one '
     'backend, which may share a login', _m086_providers),
    (87, 'channels: provider_stream_id, the provider\'s stream id out of the stream URL, '
     'stamped at sync and backfilled', _m087_channel_provider_stream_id),
    (88, 'channels: duplicate_cluster_id + is_duplicate_loser, the stored duplicate fold, '
     'replacing is_duplicate_stream_url', _m088_duplicate_fold),
    (89, 'accounts: stream_host, the host most of the account\'s stream URLs are on, stamped '
     'at sync and backfilled', _m089_account_stream_host),
    (90, 'recordings: rule_id, the auto-record rule that made a recording',
     _m090_recording_rule_id),
    (91, 'rule_matches: rec_name, the name an auto-record rule last gave its recording',
     _m091_rule_match_rec_name),
    (92, 'auto_rules: last_problems, the showings a check that ran could not schedule, '
     'split out of last_error', _m092_auto_rule_last_problems),
    (93, 'recordings: converted_gap_seconds, video the conversion lost that the source has, '
     'checked before the source is deleted', _m093_recording_converted_gap_seconds),
    (94, 'account_sync_logs: categories_added/categories_removed, the provider categories a '
     'sync found new or gone', _m094_sync_log_category_changes),
    (95, 'channel_health_exclusions: drop the duplicate unique index migration 50 left beside '
     'the table constraint', _m095_drop_duplicate_exclusion_index),
    (96, 'channel_groups: rebuild so the stored DEFAULT for format_strategy reads '
     'highest_score', _m096_channel_groups_strategy_default),
    (97, 'recording_events: FILE_MOVED rows that recorded a failed move-on-complete move to '
     'FILE_MOVE_FAILED', _m097_file_move_failed_event_type),
    (98, 'channel_hide_rules: the default global name rules that hide provider divider rows',
     _m098_default_hide_rules),
    (99, 'accounts + channel_groups: is_example, what "Try it with example channels" created',
     _m099_is_example),
    (100, 'channel_groups + on_demand_test_jobs: the system "TV Guide Channels" rows become '
     '"TV Guide health check"', _m100_rename_system_check),
    (101, 'alerts: cleared_by_app, an alert the app took down because its condition ended',
     _m101_alert_cleared_by_app),
    (102, 'channels.epg_source_id and epg_alternate_entries.channel_id: indexes for the '
     'per-source counts and the per-channel deletes that scanned', _m102_epg_source_indexes),
    (103, 'recording_segments: reconnect_count + reconnects_truncated, the in-process '
     'reconnects a segment\'s close counted off its stderr', _m103_segment_reconnects),
    (104, 'recordings: format_survey_main/first/other_seconds, the whole-file format '
     'survey\'s verdict for the Recordings list, backfilled from the survey events',
     _m104_format_survey_verdict),
    (105, 'recording_segments: probe_settled_resolution/fps/at, the format the pin\'s '
     'segment was carrying a while after it opened', _m105_segment_settled_probe),
    (106, 'epg_scans + epg_scan_schedules + epg_scan_schedule_channels + epg_scan_links: '
     'the EPG similarity scan\'s last result', _m106_epg_scans),
    (107, 'accounts: rebuild with AUTOINCREMENT so a deleted account\'s id is never re-issued',
     _m107_accounts_autoincrement),
    (108, 'auto_rules + saved searches: a stored Programs search names its search fields and '
     'standing options, so a changed default cannot change it', _m108_stored_searches_explicit),
    (109, 'tags: the built-in 4k tag for the UHD and HDR title markers', _m109_default_4k_tag),
    (110, 'recordings: gave_up_reason, why a capture ended before its stop time and joined '
     'what it held', _m110_recording_gave_up_reason),
    (111, 'recordings: track_end_gap_seconds, how far apart the picture and sound end',
     _m111_recording_track_end_gap),
    (112, 'sports_leagues + sports_follows + sports_teams + sports_fetches + sports_state + '
     'sports_events: the local schedule from TheSportsDB', _m112_sports_schedule),
    (113, 'epg_entries + epg_alternate_entries: is_live and is_new, the XMLTV <live/> and '
     '<new/> marks', _m113_epg_live_new_marks),
    (114, 'account_hosts + account_logins: rebuild so position carries the DEFAULT 0 a fresh '
     'build has', _m114_position_defaults),
    (115, 'sports_matches + sports_league_categories, and the trust and guide-start columns: '
     'matching TheSportsDB\'s events to the guide', _m115_sports_matches),
    (116, 'recording_sports: the TheSportsDB event a recording is, as a snapshot for its page and '
     'its .nfo', _m116_recording_sports),
    (117, 'sports_images + recording_sports poster and thumb addresses: TheSportsDB\'s artwork for a '
     'recording\'s event', _m117_sports_images),
    (118, 'sports tables: rebuild so every defaulted column carries the DEFAULT a fresh build '
     'has', _m118_sports_defaults),
    (119, 'auto_rules: the league or team a rule is about, and its two TheSportsDB options',
     _m119_rule_sports),
    (120, 'rule_matches: sports_event_tsdb_id and sports_start_from, the game a rule recorded from '
     'an event channel and where its start came from',
     _m120_rule_match_event),
    (121, 'recordings: sports_name_template, a template-made name waiting for its TheSportsDB '
     'fields', _m121_sports_name_template),
    (122, 'recording_profiles: prefer_sports_poster, TheSportsDB\'s poster ahead of the pinned one',
     _m122_prefer_sports_poster),
    (123, 'recording_profiles: a pinned background, and prefer_sports_poster renamed '
     'prefer_sports_art', _m123_profile_background),
    (124, 'sports_feed_channels, sports_leagues.feed_league_channels and sports_events.feed_number: '
     'ChannelBin\'s own sports channels on the output feed', _m124_sports_feed_channels),
    (125, 'channels.on_output + channel_groups.on_output + output_feed_plays: the IPTV output\'s '
     'own switch and its play log', _m125_output_feed_page),
    (126, 'sports_events.live_now_at + live_now_until: Go live now, a game opened early on the '
     'sports channels carrying it', _m126_sports_live_now),
    (127, 'sports_teams: color1-3, short_name and badge_url, a team\'s look on a sports channel\'s '
     'waiting screen, asked again for every team that has none', _m127_sports_team_look),
    (128, 'sports_teams.own_names: the names a person adds for a team', _m128_sports_team_own_names),
    (129, 'sports_events.feed_moved_at + feed_moved_from + feed_moved_by: a league game placed again '
     'after a collision on its numbered channel', _m129_sports_feed_moved),
    (130, 'recording_profiles + recordings: move_when_account_full, whether a recording may move '
     'to another channel with the same program when its account is full',
     _m130_move_when_account_full),
    (131, 'sports_up_next_channels: the Up next channels on the output feed, ChannelBin\'s own '
     'picture of the coming games', _m131_sports_up_next),
    (132, 'sports_events.guide_behind_start: the start the guide still lists for a game TheSportsDB '
     'has moved', _m132_sports_guide_behind),
    (133, 'recordings.sports_record_tsdb_id: the game a league page\'s Record made the recording for',
     _m133_sports_record_mark),
    (134, 'recordings.sports_window_start/stop and sports_cover_for_id: automated recordings of a game '
     'follow its time', _m134_sports_follow),
    (135, 'auto_rules.sports_sessions: whether a rule about a league records its practice, qualifying '
     'and shootouts', _m135_rule_sports_sessions),
    (136, 'recordings.sports_start_from: where a Record-made event-channel recording\'s start came from',
     _m136_recording_start_from),
    (137, 'account_stream_checks: a few of an account\'s channels test-played to show its stream '
     'URLs play at all', _m137_account_stream_checks),
    (138, 'account_hosts + account_logins + logins: the on/off switch on every host and login, '
     'and the playlist\'s own host and login as rows', _m138_playlist_rows),
    (139, 'account_hosts + account_logins: switched_at, when the user last moved the row\'s switch',
     _m139_switched_at),
    (140, 'login_blocks: time windows the user keeps ChannelBin off one login', _m140_login_blocks),
    (141, 'host_checks: each listed host\'s lookup, connect and answer, timed', _m141_host_checks),
    (142, 'output_feed_plays.account_seconds + account_stat_days.output_seconds + '
          'account_stat_state.play_watermark: time each account streamed to IPTV players',
     _m142_output_seconds),
    (143, 'channel_hide_rules.account_counts: what each hide rule matches on each account',
     _m143_hide_rule_account_counts),
    (144, 'recordings.source_channel_id: the channel whose listing a recording was made from',
     _m144_recording_source_channel),
    (145, 'pip_channels: picture-in-picture channels on the output feed', _m145_pip_channels),
    (146, 'epg_source_channels detail counts + epg_source_refreshes + epg_source_agreements: '
          'the EPG source scorecard', _m146_epg_scorecard),
    (147, 'epg_findings + case-folded EPG id indexes: the EPG findings check',
     _m147_epg_findings),
    (148, 'epg_sources.owner_provider_id + is_account_guide, provider_epg_order, '
          'accounts.epg_order_mode: EPG sources at the provider level', _m148_provider_epg),
    (149, 'epg_channel_stretches: a guide continued past the end of its first source',
     _m149_epg_channel_stretches),
    (150, 'epg_sources.expires_on: an expiration date on an EPG source', _m150_epg_source_expiry),
    (151, 'epg_source_games: which followed sports games each EPG source would match',
     _m151_epg_source_games),
    (152, 'output_feed_logins + output_feed_plays.feed_login: logins for other users on the IPTV '
          'output', _m152_output_feed_logins),
    (153, 'output_feed_logins.lineup: the channels each login for another user gets',
     _m153_output_feed_login_lineup),
    (154, 'output_feed_logins.accounts: the IPTV accounts each login for another user plays from',
     _m154_output_feed_login_accounts),
    (155, 'login_hosts: the hosts of the reseller who sold a login', _m155_login_hosts),
    (156, 'output_feed_logins.provider_direct + full_refusals: per-login switches the main IPTV '
          'output login used to have alone', _m156_output_feed_login_switches),
    (157, 'output_feed_logins.lineup_except: the channels each IPTV output login is kept from',
     _m157_output_feed_login_lineup_except),
    (158, 'channel_replacements + ix_channels_provider_stream_id: a channel that took the place of '
          'one its playlist stopped listing', _m158_channel_replacements),
    (159, 'output_categories + output_items: the IPTV output\'s categories with fixed ids, and where '
          'each channel sits in them', _m159_output_arrangement),
    (160, 'output_feed_logins.category_order + output_login_categories + output_login_items: what '
          'one IPTV output login has of its own in the arrangement', _m160_output_login_arrangement),
    (161, 'sports_events.channel_check_at + channel_check: the last check of a game\'s channels',
     _m161_sports_channel_check),
    (162, 'mcp_events: the AI MCP page\'s History', _m162_mcp_events),
    (163, 'channel_groups.delete_at: when a person wants a group and its health check deleted',
     _m163_channel_group_delete_at),
    (164, 'sports_leagues.badge_url: a league\'s badge, its numbered channels\' icon on the IPTV output',
     _m164_sports_league_badge),
    (165, 'output_feed_logins.watched_seconds + last_watched_at + watched_since: how long each IPTV '
          'output login has watched, and when it last did', _m165_output_login_watched),
    (166, 'output_categories.hidden + changed_at + item_sort, output_arrangement_state, '
          'channels.provider_position, placed_auto dropped: the Channels on the IPTV output page\'s '
          'hiding and sorts', _m166_output_sorts),
    (167, 'output_dynamic_categories, output_dynamic_members, output_category_changes, '
          'output_category_change_rows: an IPTV output category a saved search fills',
     _m167_output_dynamic_categories),
    (168, 'on_demand_test_jobs.output_category_id: the health check a dynamic IPTV output '
          'category owns', _m168_dynamic_category_checks),
    (169, 'channel_tests.scope + channels.stream_observed + health_rescore_pending: whose fact a '
          'health observation is, the stream\'s or one account\'s', _m169_observation_scope),
    (170, 'channel_tests.confirms_test_id: the test a second account\'s test was run to settle',
     _m170_test_confirms),
    (171, 'channel_tests.game_check_event_id: the game whose health check ran a test',
     _m171_test_game_check),
    (172, 'channel_avoids + sports_matches.avoid_id: a channel kept off games, with why',
     _m172_channel_avoids),
    (173, 'check_line: health checks waiting for the tester', _m173_check_line),
    (174, 'output_feed_play_stretches: each channel an IPTV output play was on, with its login and host',
     _m174_output_play_stretches),
    (175, 'who carried it: logins rebuilt so an id is never reused, logins.home_account_id, the '
          'carrier on recording_segments, channel_tests, output_feed_play_stretches and '
          'channel_events, account_stat_login_days', _m175_carrier_attribution),
    (176, 'provider_channels + channels.provider_channel_id: one stored row per stream',
     _m176_provider_channels),
    (177, 'channel_group_members.provider_channel_id: a group member is a provider channel',
     _m177_group_member_channels),
    (178, 'recordings.provider_channel_id + rule_matches.provider_channel_id: a recording '
          'and a rule pick are of a provider channel', _m178_recording_targets),
    (179, 'provider_channels.on_output + output_dynamic_members.provider_channel_id: the IPTV '
          'output lists and plays provider channels', _m179_output_provider_channels),
    (180, 'the guide tables, the first source and a group\'s listings pin name a provider '
          'channel: one guide per stream', _m180_provider_guides),
    (181, 'provider_channels holds a person\'s answers about a channel and the stream\'s '
          'health score', _m181_channel_answers),
    (182, 'provider_channels holds a channel\'s own guide row and its place in the guide',
     _m182_guide_rows),
    (183, 'sports_matches.provider_channel_id + recordings.source_provider_channel_id: a sports '
          'match and a recording\'s source listing are of a provider channel',
     _m183_sports_match_channels),
    (184, 'provider_lineups, their entries, the listing order and what the placement writes '
          'on provider_channels: a curated channel list owned by a provider',
     _m184_provider_lineups),
    (185, 'channels.lineup_place + stream_carried: each row holds a copy of what a list '
          'leaves it out on', _m185_channel_list_copies),
    (186, 'providers.hide_uncarried -> show_uncarried, each value turned around: the column '
          'reads as its setting does', _m186_show_uncarried),
    (187, 'lineup_conversions + account_stat_days.lineup_id: an account that is really a '
          'curated list becomes a lineup', _m187_list_accounts),
    (188, 'channels: ix_channels_standing holds the lineup columns, so it covers the standing '
          'breakdown again once a lineup exists', _m188_standing_index_lineups),
    (189, 'sports_source_games, _teams, _fetches, _state + sports_leagues.espn_enabled: ESPN\'s '
          'copy of a followed league\'s games beside TheSportsDB\'s', _m189_sports_sources),
    (190, 'sports_events.espn_on_* + espn_called_off*, sports_source_outcomes, _call_days: a game ESPN '
          'says is still on keeps recording', _m190_espn_kept_on),
    (191, 'sports_events.found_by + found_via: how each game was first found', _m191_sports_found_by),
    (192, 'channels.catchup + catchup_days: what each account\'s feed says about the channel\'s '
          'archive of past programs', _m192_channel_catchup),
    (193, 'history rows naming a channel id no channel has lose the id',
     _m193_rows_naming_gone_channels),
    (194, 'channel_tests.not_counted + not_counted_event_id: a failure of an event or team '
          'channel before its game is kept out of the health score', _m194_tests_not_counted),
    (195, 'sports_source_games.bowl: the bowl a source names for a game', _m195_source_game_bowl),
    (196, 'channels.lineup_name + lineup_category + lineup_logo_url and the name index on the '
          'shown name: a row holds what its lineup shows it under', _m196_channel_shown_names),
    (197, 'logo_files: the logos the logo routes fetched and kept, one row per address',
     _m197_logo_files),
    (198, 'accounts.exp_date_override, logins.exp_date_override + provider_exp_date, '
          'provider_status, provider_read_at, provider_read_error: an IPTV subscription\'s '
          'end date set by hand, and a typed login\'s own', _m198_subscription_end_dates),
    (199, 'the TV Guide health check belongs to the TV Guide: its memberless channel group and '
          'channel_groups.is_system are gone', _m199_guide_check_owns_itself),
    (200, 'channel collections: output_dynamic_members and output_category_changes belong to a '
          'category or a collection, output_dynamic_members.check_off_at, '
          'on_demand_test_jobs.collection_id', _m200_channel_collections),
    (201, 'an IPTV output category a search fills is a channel collection put on the output: its '
          'members, history and health check move to the collection with every id kept; '
          'output_dynamic_categories.collection_id + name_follows, '
          'output_dynamic_members.output_off_at', _m201_categories_on_collections),
    (202, 'health_check_profiles.skip_checked + on_demand_test_jobs.last_run_note: a check can leave '
          'out channels already checked, and says so; channel_tests.run_kind: what ran a test', _m202_skip_checked),
    (203, 'epg_channel_offsets: a person can move one source\'s listings for a channel earlier or '
          'later', _m203_epg_channel_offsets),
    (204, 'player_devices: the TVs paired with ChannelBin through the player API',
     _m204_player_devices),
    (205, 'recording from a ChannelBin TV: output_feed_logins.can_record + can_watch_recordings, '
          'recordings.made_by_login_id + made_by_device, player_devices.decoders',
     _m205_recordings_from_a_tv),
    (206, 'output_feed_logins.is_guest + guest_move + guest_move_keep: whether a login is a guest\'s, '
          'and what its TVs may do about a channel with something wrong', _m206_guest_logins),
    (207, 'output_feed_logins.ask_after_minutes: how long a ChannelBin TV plays before it is asked '
          '"Are you still watching?"', _m207_still_watching),
    (208, 'player_messages + player_message_tvs: messages sent to ChannelBin TVs, and which TVs have '
          'read each', _m208_player_messages),
    (209, 'provider_channels.guide_resolve_asks: a guide choice asked for again while one is being '
          'made is not lost; the activity of deleted lineups goes', _m209_guide_resolve_asks),
    (210, 'sports_events.home_score, away_score, race_result + sports_leagues.standings: results and '
          'tables for the Up next channels', _m210_sports_results),
    (211, 'channel_tests.not_counted: a check of an event or team channel outside its game\'s time '
          'is kept out of the health score, pass or fail', _m211_tests_outside_game),
    (212, 'Use PPV, event and team channels stays on for an install that used them before the switch '
          'existed', _m212_event_channels_on),
    (213, 'output_categories.tv_hide_quiet + tv_hours_before: ChannelBin TV hides the channels of a '
          'category that have nothing on', _m213_tv_hides_quiet),
    (214, "output_categories.tv_sort_events: ChannelBin TV lists a league's sports channels by when "
          'their games start', _m214_tv_sorts_events),
    (215, 'output_categories.tv_sort_events starts on', _m215_tv_sorts_events_by_default),
    (216, "output_categories.tv_name_games + tv_one_row: ChannelBin TV names a league's sports channels "
          'after their games, one row per game', _m216_tv_names_games),
    (217, 'player_devices.app_settings + app_settings_offer: what each ChannelBin TV is set to show',
     _m217_tv_settings),
    (218, 'output_feed_play_stretches.account_seconds + output_feed_plays.shared_with: plays sharing '
          'one connection count its time on the account once, and say who they shared it with',
     _m218_shared_time),
    (219, 'output_feed_play_stretches.rode_recording_id: a stretch of a play read from a recording\'s file',
     _m219_stretch_rode_recording),
    (220, 'player_messages.restart_notice: the notice a restart sends the TVs, which the next start '
          'takes down', _m220_restart_notice),
    (221, 'game_channel_marks: the channels marked for one game, whose like go after its others',
     _m221_game_channel_marks),
    (222, "event_categories: a person's answer on which categories are PPV, event or team channels, and "
          'the ones found by their guide', _m222_event_categories),
    (223, "sports_matches of a team's own channel: one per game and channel", _m223_team_channel_matches),
    (224, 'output_feed_logins.can_rewind: whether a ChannelBin TV on the login may pause and rewind '
          'live TV', _m224_login_can_rewind),
    (225, 'on_demand_test_jobs.run_state, check_line.not_before, and what an EPG source and a '
          'lineup need to be refreshed again after a restart', _m225_restart_resume),
    (226, "output_entries and output_listings: what a person puts in a category of their own on the "
          'IPTV output, and the feed id of each channel there', _m226_own_categories),
    (227, "output_category_bars and output_listings.held_*: the bar of a category of the owner's own, and "
          'which channels it holds back', _m227_own_category_bars),
    (228, 'player_stretch_readings: what a ChannelBin TV said it was drawing during each stretch of '
          'a play', _m228_player_stretch_readings),
    (229, "channel_hide_rules: the default rule that hides a lineup's repeated headings",
     _m229_lineup_heading_rule),
    (230, 'commercial_checks: what the commercial detector said of the channels ChannelBin TVs watched',
     _m230_commercial_checks),
]

CURRENT_SCHEMA_VERSION = SCHEMA_MIGRATIONS[-1][0]


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def is_fresh_db() -> bool:
    """True if this is a brand-new database. Must be called BEFORE db.create_all() -
    keyed on the recordings table, which has existed since the initial schema."""
    conn = db.engine.raw_connection()
    try:
        cur = conn.cursor()
        row = cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='recordings'"
        ).fetchone()
        return row is None
    finally:
        conn.close()


def run_migrations(fresh_db: bool, cfg: dict):
    """Bring the DB to CURRENT_SCHEMA_VERSION. Called from create_app() right after
    db.create_all(). Fresh DBs are stamped current (create_all already built the full
    schema); existing DBs run any pending steps in order, snapshotting first.

    `cfg` is the merged config create_app() is already holding, and it is required rather
    than re-read here: the snapshot's destination is a filesystem path, and a path resolved
    from a fresh load_config() is resolved against the REAL install no matter whose database
    is being migrated (dev/changelog/936).
    """
    conn = db.engine.raw_connection()
    try:
        cur = conn.cursor()
        db_version = cur.execute('PRAGMA user_version').fetchone()[0]

        if fresh_db:
            cur.execute(f'PRAGMA user_version = {CURRENT_SCHEMA_VERSION}')
            conn.commit()
            log.info('Fresh database created at schema version %d (ChannelBin %s)',
                     CURRENT_SCHEMA_VERSION, __version__)
            return

        if db_version > CURRENT_SCHEMA_VERSION:
            msg = (
                f'Database is at schema version {db_version}, but this build of ChannelBin '
                f'({__version__}) only knows schema version {CURRENT_SCHEMA_VERSION}. '
                'The database was created by a newer version - upgrade the code, or restore '
                'the pre-migration DB backup that matches this version (see database.backup_dir).'
            )
            log.critical(msg)
            raise SystemExit(msg)

        pending = [(v, d, fn) for v, d, fn in SCHEMA_MIGRATIONS if v > db_version]
        if not pending:
            return

        _backup_before_migration(cur, db_version, pending[0][0], cfg)

        for version, description, fn in pending:
            _note_step_started(conn, cur, version)
            log.info('Applying schema migration %d: %s', version, description)
            start = time.monotonic()
            try:
                fn(conn, cur)
                duration_ms = int((time.monotonic() - start) * 1000)
                cur.execute(f'PRAGMA user_version = {version}')
                cur.execute(
                    'INSERT INTO schema_migrations '
                    '(version, description, app_version, applied_at, duration_ms) '
                    'VALUES (?, ?, ?, ?, ?) '
                    'ON CONFLICT(version) DO UPDATE SET '
                    'description=excluded.description, app_version=excluded.app_version, '
                    'applied_at=excluded.applied_at, duration_ms=excluded.duration_ms',
                    (version, description, __version__, datetime.utcnow(), duration_ms),
                )
                # The attempt record closes in the stamp's own transaction, so "started and
                # not finished" can only ever mean the stamp did not land.
                cur.execute('UPDATE migration_backfills SET completed_at = ? WHERE name = ?',
                            (_utc_stamp(), _step_ledger_name(version)))
                conn.commit()
            except Exception:
                conn.rollback()
                log.critical('Schema migration %d failed - startup aborted. The DB snapshot '
                             'taken before this run is intact.', version)
                raise
            log.info('Schema migration %d applied in %d ms', version, duration_ms)
    finally:
        conn.close()


def _backup_before_migration(cur, db_version: int, first_pending: int, cfg: dict):
    """Snapshot the DB via VACUUM INTO before any pending migration runs. This is the
    entire rollback story (no down-migrations exist), so a failed snapshot aborts startup
    rather than silently migrating an un-backed-up DB.

    Both paths come from the caller's `cfg`, never a fresh load_config(), and the
    destination is derived from the database being migrated rather than from the app root
    (config.db_backup_dir). The two are the same directory in production and are not the
    same directory anywhere else: a re-read - or, after that was fixed, a cfg that
    overrode only database.path - resolved every snapshot to the running install's
    instance/db-backups even when the cursor belonged to some other database, and the
    pruner then evicted the operator's real snapshots to keep three copies of an empty one
    (dev/changelog/936, dev/changelog/1052).
    """
    from .config import (resolve_app_path, ensure_private_dir, db_backup_dir,
                         legacy_app_root_db_backup_dir)
    from .tz_utils import get_display_tz
    db_cfg = cfg.get('database', {})
    if not db_cfg.get('pre_migration_backup', True):
        log.warning('database.pre_migration_backup is false - migrating from schema version '
                    '%d without a snapshot', db_version)
        return
    backup_dir = db_backup_dir(cfg)
    legacy_dir = legacy_app_root_db_backup_dir(cfg)
    if legacy_dir and glob.glob(os.path.join(legacy_dir, 'dvr-pre-schema-v*.db')):
        log.warning('Pre-migration snapshots now go to %s, beside the database being '
                    'migrated. Older snapshots are still in %s - they are left intact and '
                    'are no longer pruned; move or delete them yourself.',
                    backup_dir, legacy_dir)
    ts = datetime.now(tz=get_display_tz()).strftime('%Y-%m-%d-%H-%M-%S')
    name = f'dvr-pre-schema-v{first_pending}-{ts}.db'
    dest = os.path.join(backup_dir, name)
    # VACUUM INTO needs SQLite file locking on the destination, which network mounts
    # (/dvr is CIFS on this install) don't support - "database is locked". Snapshot to a
    # local temp file next to the DB first, then move it (a plain file copy works anywhere).
    # Transiently needs ~DB-size free space on the DB's own filesystem.
    tmp_dest = os.path.join(os.path.dirname(resolve_app_path(db_cfg['path'])), f'.{name}.tmp')
    try:
        # The snapshot carries the accounts table's plaintext provider credentials - 0700.
        ensure_private_dir(backup_dir)
        start = time.monotonic()
        cur.execute('VACUUM INTO ?', (tmp_dest,))
        shutil.move(tmp_dest, dest)
        log.info('Pre-migration DB backup created: %s (%.1fs)', dest, time.monotonic() - start)
    except Exception as exc:
        msg = (
            f'Pre-migration database backup to {dest} failed ({exc}) - refusing to migrate '
            'without a snapshot. Fix the backup location (database.backup_dir) or set '
            'database.pre_migration_backup: false to skip backups.'
        )
        try:
            os.remove(tmp_dest)
        except OSError:
            pass  # best-effort cleanup of a partial local snapshot
        log.critical(msg)
        raise SystemExit(msg)
    _prune_migration_backups(backup_dir, db_cfg.get('migration_backups_keep', 3),
                             exclude_path=dest)


def _prune_migration_backups(backup_dir: str, keep: int, exclude_path: str = None):
    """Keep the newest `keep` backups by mtime, except `exclude_path` - normally the
    snapshot _backup_before_migration just took - which is always kept regardless of
    its mtime rank. mtime alone isn't a reliable "newest" signal (clock skew, a
    touched/copied file), so the backup this run is about to depend on must not be
    prunable by mtime ordering."""
    if keep <= 0:  # 0 = keep all
        return
    exclude_path = os.path.abspath(exclude_path) if exclude_path else None
    candidates = [b for b in glob.glob(os.path.join(backup_dir, 'dvr-pre-schema-v*.db'))
                 if os.path.abspath(b) != exclude_path]
    candidates.sort(key=os.path.getmtime, reverse=True)
    remaining_keep = keep - 1 if exclude_path else keep
    for old in candidates[max(remaining_keep, 0):]:
        try:
            os.remove(old)
            log.info('Pruned old pre-migration DB backup: %s', old)
        except OSError as exc:
            log.warning('Could not prune DB backup %s: %s', old, exc)


# ---------------------------------------------------------------------------
# Baseline backfills (pre-versioning era; referenced only by _m001_baseline)
# ---------------------------------------------------------------------------

def _backfill_url_normalization():
    from .database import Channel, Account
    from .accounts import normalize_url
    accounts = Account.query.all()
    count = 0
    for acc in accounts:
        for ch in Channel.query.filter_by(account_id=acc.id).all():
            normalized = normalize_url(ch.stream_url, acc)
            if normalized != ch.stream_url:
                ch.stream_url = normalized
                count += 1
    db.session.commit()
    if count:
        log.info('Backfill: normalized stream_url for %d channels', count)


def _backfill_duplicate_flags():
    """Nothing to compute here any more. The flag this filled was replaced by the duplicate
    fold's columns in migration 88, which registers its own obligation to compute them from
    the current rows (app/duplicate_streams.py) - and a database old enough to reach this
    line has not crossed 88 yet, so that pass still lies ahead of it."""
    log.info('Backfill: duplicate flags are computed by migration 88')


def _backfill_health_scores():
    """One-time pass to compute Channel.health_score from existing ChannelTest history for
    channels synced before these columns existed.

    Scoped to test-derived history only - reconstructing which historical FAILED recordings
    were genuinely channel-attributable (vs. a local disk-space/DVR-dir/conversion issue)
    from stored data alone isn't reliable, so recordings start contributing to the score
    prospectively from here forward (see app/health_score.py) rather than being backfilled.

    Channels that already carry a score are skipped, and that is load-bearing rather than an
    optimization: blend_health_score folds each test into the channel's *current* score, so
    this is the one backfill that is an increment and not a recompute. Its ledger obligation
    (dev/changelog/686) is cleared in a separate commit from its own, so a crash in that gap
    re-runs it - which without this filter would blend every historical test onto an already
    complete score a second time and silently invent a different number.
    """
    import json
    from .database import Channel, ChannelTest
    from .health_score import score_test_quality, blend_health_score
    from .config import load_config
    cfg = load_config()
    count = 0
    for channel in Channel.query.filter(Channel.health_score.is_(None)):
        tests = ChannelTest.query.filter_by(channel_id=channel.id) \
            .order_by(ChannelTest.test_started_at).all()
        if not tests:
            continue
        for test in tests:
            result = score_test_quality(test, cfg)
            if result is None:
                continue
            quality, quality_breakdown = result
            new_score, new_count, new_updated_at, blend_breakdown = blend_health_score(
                channel, quality, test.test_started_at, 1, cfg
            )
            channel.health_score = new_score
            channel.health_score_sample_count = new_count
            channel.health_score_updated_at = new_updated_at
            test.quality_score = quality
            test.lifetime_score_after = round(new_score)
            test.quality_breakdown = json.dumps(quality_breakdown)
            test.blend_breakdown = json.dumps(blend_breakdown)
        count += 1
    db.session.commit()
    if count:
        log.info('Backfill: computed health_score for %d channels from existing test history', count)


def _backfill_consecutive_test_failures():
    """One-time pass computing each channel's current trailing consecutive-FAILED streak
    (CANCELLED rows skipped entirely - neither extending nor resetting it, same exclusion
    score_test_quality already applies) from existing ChannelTest history, for channels
    tested before this column existed.

    One query for every non-CANCELLED ChannelTest row, not one per channel - measured
    73.5s for 137,897 channels on the per-channel version (dev/changelog/478), almost all
    of it spent on channels with zero test rows. Only channels that were ever tested
    reach the streak loop below."""
    from collections import defaultdict
    from .database import Channel, ChannelTest, TEST_STATUS_CANCELLED, TEST_STATUS_FAILED
    by_channel = defaultdict(list)
    for channel_id, status in (
            db.session.query(ChannelTest.channel_id, ChannelTest.status)
            .filter(ChannelTest.status != TEST_STATUS_CANCELLED)
            .order_by(ChannelTest.channel_id, ChannelTest.test_started_at.desc())
            .all()):
        by_channel[channel_id].append(status)

    count = 0
    if by_channel:
        for channel in Channel.query.filter(Channel.id.in_(by_channel.keys())).all():
            streak = 0
            for status in by_channel[channel.id]:
                if status != TEST_STATUS_FAILED:
                    break
                streak += 1
            if streak:
                channel.consecutive_test_failures = streak
                count += 1
    db.session.commit()
    if count:
        log.info('Backfill: computed consecutive_test_failures for %d channels from existing '
                 'test history', count)
