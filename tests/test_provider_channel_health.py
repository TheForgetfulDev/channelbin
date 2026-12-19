"""A person's answers about a channel and a stream's score are held once, on the provider
channel (app/channel_answers.py, app/health_score.py, app/health_recompute.py;
dev/docs/DESIGN-provider-lineups.md 3.2 and 12, dev/changelog/2042).

What is pinned here:

  - an answer given on one account's row (notes, the default profile, pacing, the health
    check switch) is stored on the provider channel and on every row of it, through the one
    writer, and no row's copy differs from its channel's after any recompute;
  - a row that comes to carry a channel takes that channel's answers; a channel that splits
    off keeps what was said about it; two channels that merge meet by the merge rule, and
    every disagreement is on the channel's timeline;
  - the upgrade's backfill does the same for a database whose answers are only on the rows;
  - the stream's own score counts the stream-scoped observations of every row and nothing
    that is one account's, whether it is blended as an observation lands or replayed;
  - deleting one account's row keeps what it observed about the stream on a row that stays;
  - the answers have one writer.

No network, no real ffmpeg - see CLAUDE.md, Testing.
Run standalone:
  python3 -m unittest tests.test_provider_channel_health
"""
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import func, select, text  # noqa: E402

from app import channel_answers, db, duplicate_streams  # noqa: E402
from app.channel_tester import TestSignals  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    CHANNEL_ANSWERS, CHANNEL_ANSWERS_MERGED, SCOPE_STREAM, SCOPE_UNCONFIRMED,
    TEST_STATUS_COMPLETED, TEST_STATUS_FAILED, Channel, ChannelEvent, ChannelHealthExclusion,
    ChannelTest, ProviderChannel, RecordingProfile,
)
from app.health_recompute import (  # noqa: E402
    SOURCE_TEST, apply_rollback, keep_stream_history, raise_scope, replay, stream_ledger,
)
from app.health_score import apply_test_health_observation  # noqa: E402
from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'app')
REFUSED = 'Server returned 401 Unauthorized (authorization failed)'
TIMED_OUT = 'Connection timed out'
SHARED = 'http://streams.example/live/u/p/501.ts'


class _Case(unittest.TestCase):
    """One stream on two accounts (`a` and `b`, one stream URL) and a channel of account A's
    own (`solo`), every row as a sync inserts it until the first recompute."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.acct_a = seed.make_account(name='harbor-one')
        self.acct_b = seed.make_account(name='harbor-two')
        self.a = self.row(self.acct_a, 'Harbor News', SHARED)
        self.b = self.row(self.acct_b, 'Harbor News HD', SHARED)
        self.solo = self.row(self.acct_a, 'Harbor Weather', 'http://streams.example/live/u/p/9.ts')
        db.session.commit()
        self.a_id = self.a.id
        self.recompute()
        self.cfg = load_config()
        self._age = 600

    def tearDown(self):
        self.t.cleanup()

    def row(self, account, name, url, **kw):
        ch = seed.make_channel(account, name=name, provider_channel=False, **kw)
        ch.stream_url = ch.raw_stream_url = url
        db.session.flush()
        return ch

    def recompute(self):
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()

    def pc(self, channel):
        db.session.expire_all()
        return db.session.get(ProviderChannel, db.session.get(Channel, channel.id).provider_channel_id)

    def fresh(self, channel):
        db.session.expire_all()
        return db.session.get(Channel, channel.id)

    def disagreeing(self):
        return db.session.execute(
            select(func.count(Channel.id)).where(channel_answers.disagreeing_expr())).scalar()

    def merged_events(self):
        return ChannelEvent.query.filter_by(event_type=CHANNEL_ANSWERS_MERGED).all()

    def observe(self, channel, status=TEST_STATUS_COMPLETED, stderr=''):
        self._age -= 10
        played = status == TEST_STATUS_COMPLETED
        ct = seed.make_channel_test(
            channel, status=status, connected=played, duration_seconds=120,
            frame_pct=100.0 if played else None, drop_count=0, error_detail=stderr or None)
        ct.test_started_at = datetime.utcnow() - timedelta(minutes=self._age)
        db.session.commit()
        apply_test_health_observation(self.t.app, ct.id, signals=TestSignals(stderr=stderr))
        db.session.expire_all()
        return db.session.get(ChannelTest, ct.id)


class StoreTests(_Case):
    def test_an_answer_given_on_one_row_is_the_channels(self):
        profile = RecordingProfile(name='Sports')
        db.session.add(profile)
        db.session.commit()
        channel_answers.store(self.fresh(self.a), notes='Feed drops at night',
                              default_profile_id=profile.id, pace_realtime=True,
                              test_enabled=False)
        db.session.commit()
        for holder in (self.pc(self.a), self.fresh(self.a), self.fresh(self.b)):
            self.assertEqual(holder.notes, 'Feed drops at night')
            self.assertEqual(holder.default_profile_id, profile.id)
            self.assertIs(holder.pace_realtime, True)
            self.assertIs(holder.test_enabled, False)
        self.assertIsNone(self.fresh(self.solo).notes)
        self.assertTrue(self.fresh(self.solo).test_enabled)
        self.assertEqual(self.disagreeing(), 0)

    def test_the_channel_pages_routes_write_every_row(self):
        client, b_id = self.t.client, self.b.id
        self.assertEqual(client.post(f'/channels/{b_id}/notes',
                                     json={'notes': 'Second account'}).status_code, 200)
        self.assertEqual(client.post(f'/channels/{b_id}/pace-realtime',
                                     json={'pace_realtime': False}).status_code, 200)
        db.session.remove()
        self.a = db.session.get(Channel, self.a_id)
        self.assertEqual(self.fresh(self.a).notes, 'Second account')
        self.assertIs(self.fresh(self.a).pace_realtime, False)
        self.assertEqual(self.pc(self.a).notes, 'Second account')
        self.assertEqual(self.disagreeing(), 0)

    def test_something_that_is_not_an_answer_is_refused(self):
        with self.assertRaises(ValueError):
            channel_answers.store(self.fresh(self.a), hidden_override=True)

    def test_a_row_the_fold_has_not_reached_carries_its_answer_to_its_channel(self):
        late = self.row(self.acct_b, 'Harbor Late', 'http://streams.example/live/u/p/77.ts')
        channel_answers.store(late, notes='Set before the fold ran')
        db.session.commit()
        self.assertIsNone(late.provider_channel_id)
        self.recompute()
        self.assertEqual(self.pc(late).notes, 'Set before the fold ran')

    #: Assignments to a column of the same name on another model, by file and receiver.
    _OTHER_MODELS = {
        ('channel_groups.py', 'group'),         # ChannelGroup.default_profile_id, .in_guide
        ('channel_groups.py', 'g'),             # ChannelGroup.in_guide, .guide_sort_order
        ('output_feed.py', 'session'),          # RelaySession.pace_realtime
    }

    def test_the_answers_have_one_writer(self):
        """An assignment to one of the answers on a channel row anywhere but the one writer
        leaves the other accounts' rows and the provider channel behind. So does a bulk
        UPDATE of `channels` that does not write `provider_channels` beside it."""
        names = '|'.join(CHANNEL_ANSWERS)
        assign = re.compile(rf'\b(\w+)\.(?:{names})\s*=(?!=)')
        bulk = re.compile(rf"Channel\.(?:{names})\s*:|Channel\.query\b.*\.update\(\s*\{{\s*'(?:{names})'"
                          )
        offenders, bulk_sites = [], []
        for dirpath, _dirs, files in os.walk(APP_DIR):
            for name in files:
                if not name.endswith('.py') or name in ('channel_answers.py', 'migrations.py',
                                                        'database.py'):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding='utf-8') as fh:
                    lines = fh.read().splitlines()
                for n, line in enumerate(lines, 1):
                    code = line.split('#')[0]
                    found = assign.search(code)
                    # `Channel.x=...` is prose in a docstring: nothing assigns on the class.
                    if (found and found.group(1) != 'Channel'
                            and (name, found.group(1)) not in self._OTHER_MODELS):
                        offenders.append(f'{name}:{n}: {line.strip()}')
                    if bulk.search(code):
                        beside = '\n'.join(lines[n - 1:n + 6])
                        if 'ProviderChannel' not in beside:
                            offenders.append(f'{name}:{n}: {line.strip()}')
                        bulk_sites.append(name)
        self.assertEqual(offenders, [], 'Written past channel_answers.store():\n' + '\n'.join(offenders))
        # The profile delete is the one bulk writer, and it writes both tables.
        self.assertEqual(bulk_sites, ['profiles.py'])

    def test_deleting_a_profile_clears_it_on_the_channel_and_every_row(self):
        profile = RecordingProfile(name='Sports')
        db.session.add(profile)
        db.session.commit()
        profile_id = profile.id
        channel_answers.store(self.fresh(self.a), default_profile_id=profile_id)
        db.session.commit()
        db.session.remove()
        resp = self.t.client.delete(f'/api/profiles/{profile_id}')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        db.session.remove()
        self.a = db.session.get(Channel, self.a_id)
        self.assertIsNone(self.pc(self.a).default_profile_id)
        self.assertIsNone(self.fresh(self.a).default_profile_id)
        self.assertEqual(self.disagreeing(), 0)


class FoldTests(_Case):
    def test_a_row_that_joins_a_channel_takes_its_answers(self):
        channel_answers.store(self.fresh(self.a), notes='Known bad at night', test_enabled=False)
        db.session.commit()
        acct_c = seed.make_account(name='harbor-three')
        c = self.row(acct_c, 'Harbor News UK', SHARED)
        db.session.commit()
        self.recompute()
        self.assertEqual(self.fresh(c).provider_channel_id, self.fresh(self.a).provider_channel_id)
        self.assertEqual(self.fresh(c).notes, 'Known bad at night')
        self.assertIs(self.fresh(c).test_enabled, False)
        self.assertEqual(self.disagreeing(), 0)
        self.assertEqual(self.merged_events(), [])

    def test_a_row_that_already_holds_an_answer_brings_it_to_the_channel_it_joins(self):
        """A row a sync inserted a moment ago can be given an answer before the fold reaches
        it. Joining a channel another account carries must not wipe it."""
        acct_c = seed.make_account(name='harbor-three')
        c = self.row(acct_c, 'Harbor News UK', SHARED)
        channel_answers.store(c, notes='Set before the fold ran')
        db.session.commit()
        self.recompute()
        self.assertEqual(self.pc(self.a).notes, 'Set before the fold ran')
        self.assertEqual(self.fresh(self.b).notes, 'Set before the fold ran')
        self.assertEqual(self.disagreeing(), 0)

    def test_a_merge_with_rows_that_said_nothing_keeps_the_switch_on(self):
        """The switch was on for the rows that join. A channel with it off does not turn
        it off for them unsaid: on for any copy stays on, and the timeline says so."""
        other = self.row(self.acct_b, 'Harbor Weather HD', 'http://streams.example/live/u/p/10.ts')
        db.session.commit()
        self.recompute()
        channel_answers.store(self.fresh(self.solo), test_enabled=False)
        db.session.commit()
        stays = self.fresh(self.solo).provider_channel_id
        row = self.fresh(other)
        row.stream_url = row.raw_stream_url = self.fresh(self.solo).stream_url
        db.session.commit()
        self.recompute()
        merged = self.pc(self.solo)
        if merged.id != stays:
            self.skipTest('the fold kept the other channel; the default rows are then the stored side')
        self.assertIs(merged.test_enabled, True)
        self.assertIs(self.fresh(self.solo).test_enabled, True)
        events = self.merged_events()
        self.assertEqual(len(events), 1)
        self.assertIn('Health check switch is now on', events[0].detail)

    def test_a_channel_that_splits_off_keeps_what_was_said_about_it(self):
        channel_answers.store(self.fresh(self.a), notes='Shared note', pace_realtime=True)
        db.session.commit()
        shared = self.fresh(self.a).provider_channel_id
        b = self.fresh(self.b)
        b.stream_url = b.raw_stream_url = 'http://streams.example/live/u/p/502.ts'
        db.session.commit()
        self.recompute()
        split = self.pc(self.b)
        self.assertNotEqual(split.id, shared)
        self.assertEqual(split.notes, 'Shared note')
        self.assertIs(split.pace_realtime, True)
        self.assertEqual(self.pc(self.a).notes, 'Shared note')
        self.assertEqual(self.disagreeing(), 0)
        self.assertEqual(self.merged_events(), [])

    def test_two_channels_that_merge_meet_and_the_timeline_says_so(self):
        other = self.row(self.acct_b, 'Harbor Weather HD', 'http://streams.example/live/u/p/10.ts')
        db.session.commit()
        self.recompute()
        channel_answers.store(self.fresh(self.solo), notes='Kept note', test_enabled=False)
        db.session.commit()
        channel_answers.store(self.fresh(other), notes='Other note', pace_realtime=True)
        db.session.commit()
        stays = self.fresh(self.solo).provider_channel_id
        row = self.fresh(other)
        row.stream_url = row.raw_stream_url = self.fresh(self.solo).stream_url
        db.session.commit()
        self.recompute()
        merged = self.pc(self.solo)
        self.assertEqual(self.fresh(other).provider_channel_id, merged.id)
        # The health check switch was on for one of them, so it is on; pacing was set on
        # only one, so it is the channel's; of two notes one is kept and both are named.
        self.assertIs(merged.test_enabled, True)
        self.assertIs(merged.pace_realtime, True)
        # Of two notes the channel that stays keeps its own.
        self.assertEqual(merged.notes, 'Kept note' if merged.id == stays else 'Other note')
        self.assertEqual(self.disagreeing(), 0)
        event = self.merged_events()
        self.assertEqual(len(event), 1)
        self.assertIn('"Kept note"', event[0].detail)
        self.assertIn('"Other note"', event[0].detail)
        # Said in words a person reads, never as a stored value.
        for raw in ('True', 'False', 'None'):
            self.assertNotIn(raw, event[0].detail)
        extra = json.loads(event[0].extra_data)
        self.assertEqual(set(extra['kept']), {'notes', 'pace_realtime', 'test_enabled'})

    def test_a_second_recompute_changes_nothing(self):
        channel_answers.store(self.fresh(self.a), notes='Stays')
        db.session.commit()
        self.recompute()
        self.recompute()
        self.assertEqual(self.pc(self.a).notes, 'Stays')
        self.assertEqual(self.fresh(self.b).notes, 'Stays')
        self.assertEqual(self.merged_events(), [])


class MergeRuleTests(unittest.TestCase):
    def _answers(self, **kw):
        return dict(channel_answers.DEFAULTS, **kw)

    def test_a_value_set_on_only_one_row_is_the_channels(self):
        chosen, differing = channel_answers.merge(
            [self._answers(), self._answers(notes='Only here', default_profile_id=4)])
        self.assertEqual(chosen['notes'], 'Only here')
        self.assertEqual(chosen['default_profile_id'], 4)
        self.assertEqual(sorted(differing), ['default_profile_id', 'notes'])

    def test_the_first_candidate_wins_a_real_disagreement(self):
        chosen, differing = channel_answers.merge(
            [self._answers(pace_realtime=False), self._answers(pace_realtime=True)])
        self.assertIs(chosen['pace_realtime'], False)
        self.assertEqual(differing, ['pace_realtime'])

    def test_a_switch_on_for_any_copy_stays_on(self):
        chosen, differing = channel_answers.merge(
            [self._answers(test_enabled=False), self._answers(test_enabled=True)])
        self.assertIs(chosen['test_enabled'], True)
        self.assertEqual(differing, ['test_enabled'])
        chosen, differing = channel_answers.merge(
            [self._answers(test_enabled=False), self._answers(test_enabled=False)])
        self.assertIs(chosen['test_enabled'], False)
        self.assertEqual(differing, [])


class BackfillTests(_Case):
    def _owe(self):
        from app import migrations
        db.session.execute(text(migrations._BACKFILL_LEDGER_DDL))
        db.session.execute(
            text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) '
                 'VALUES (:n, :t)'),
            {'n': migrations._BF_CHANNEL_ANSWERS, 't': '2026-12-15 00:00:00'})
        db.session.commit()
        return migrations

    def _rows_as_before_the_upgrade(self):
        """Answers on the rows alone, different on the two accounts, as a database that has
        just gained the provider channel's columns holds them."""
        db.session.execute(text("UPDATE channels SET notes = 'From A', test_enabled = 0 "
                                'WHERE id = :i'), {'i': self.a.id})
        db.session.execute(text("UPDATE channels SET notes = 'From B', pace_realtime = 1 "
                                'WHERE id = :i'), {'i': self.b.id})
        db.session.execute(text("UPDATE channels SET notes = 'Alone' WHERE id = :i"),
                           {'i': self.solo.id})
        db.session.commit()
        db.session.expire_all()

    def test_every_channel_takes_its_rows_answers_and_disagreements_are_named(self):
        self._rows_as_before_the_upgrade()
        migrations = self._owe()
        channel_answers.backfill(self.cfg)
        self.assertFalse(migrations.obligation_pending(migrations._BF_CHANNEL_ANSWERS))
        shared = self.pc(self.a)
        self.assertIn(shared.notes, ('From A', 'From B'))
        self.assertIs(shared.test_enabled, True)          # on for one copy, so on
        self.assertIs(shared.pace_realtime, True)         # set on only one row
        self.assertEqual(self.pc(self.solo).notes, 'Alone')
        self.assertEqual(self.disagreeing(), 0)
        events = self.merged_events()
        self.assertEqual(len(events), 1)                  # the lone row disagreed with nobody
        self.assertIn('From A', events[0].detail)
        self.assertIn('From B', events[0].detail)

    def test_the_folds_hook_leaves_the_rows_alone_until_the_backfill_has_run(self):
        """While the obligation is pending the answers are only on the rows: copying a
        provider channel's empty columns over a row that joins it would lose them."""
        self._rows_as_before_the_upgrade()
        self._owe()
        acct_c = seed.make_account(name='harbor-three')
        self.row(acct_c, 'Harbor News UK', SHARED)
        db.session.commit()
        self.recompute()
        self.assertEqual(self.fresh(self.a).notes, 'From A')
        self.assertEqual(self.fresh(self.b).notes, 'From B')

    def test_running_it_again_changes_nothing(self):
        self._rows_as_before_the_upgrade()
        self._owe()
        channel_answers.backfill(self.cfg)
        kept = self.pc(self.a).notes
        self._owe()
        channel_answers.backfill(self.cfg)
        self.assertEqual(self.pc(self.a).notes, kept)
        self.assertEqual(len(self.merged_events()), 1)

    def test_a_run_that_stopped_partway_says_so_when_it_is_repeated(self):
        migrations = self._owe()
        db.session.execute(
            text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) '
                 'VALUES (:n, :t)'),
            {'n': f'{migrations._BF_CHANNEL_ANSWERS}.attempt', 't': '2026-12-15 00:00:00'})
        db.session.commit()
        with self.assertLogs('app.channel_answers', level='WARNING') as logs:
            channel_answers.backfill(self.cfg)
        self.assertIn('did not finish', logs.output[0])
        self.assertFalse(migrations.obligation_pending(migrations._BF_CHANNEL_ANSWERS))
        # And a first run says nothing of the kind.
        self._owe()
        with self.assertNoLogs('app.channel_answers', level='WARNING'):
            channel_answers.backfill(self.cfg)

    def test_without_an_obligation_it_does_nothing(self):
        self._rows_as_before_the_upgrade()
        channel_answers.backfill(self.cfg)
        self.assertIsNone(self.pc(self.a).notes)

    def test_the_stream_scores_are_replayed(self):
        self.observe(self.a)
        expected = self.pc(self.a).health_score
        self.assertIsNotNone(expected)
        db.session.execute(text('UPDATE provider_channels SET health_score = NULL, '
                                'health_score_sample_count = 0, health_score_updated_at = NULL'))
        db.session.commit()
        self._owe()
        channel_answers.backfill(self.cfg)
        self.assertAlmostEqual(self.pc(self.a).health_score, expected, places=6)
        self.assertEqual(self.pc(self.a).health_score_sample_count, 1)

    def test_the_step_registers_before_it_adds_a_column(self):
        """A crash between the two must leave an obligation with no column, never a column
        with no obligation (dev/changelog/686)."""
        import sqlite3
        from app import migrations
        conn = sqlite3.connect(':memory:')
        cur = conn.cursor()
        cur.execute('CREATE TABLE provider_channels (id INTEGER PRIMARY KEY)')
        seen = []
        real = migrations._register_backfill

        def _spy(conn_, cur_, name):
            cols = {r[1] for r in cur_.execute('PRAGMA table_info(provider_channels)').fetchall()}
            seen.append((name, 'notes' in cols))
            return real(conn_, cur_, name)

        migrations._register_backfill = _spy
        try:
            migrations._m181_channel_answers(conn, cur)
            migrations._m181_channel_answers(conn, cur)        # re-runnable from the top
        finally:
            migrations._register_backfill = real
        self.assertEqual(seen[0], (migrations._BF_CHANNEL_ANSWERS, False))
        cols = {r[1] for r in cur.execute('PRAGMA table_info(provider_channels)').fetchall()}
        for name in ('notes', 'default_profile_id', 'pace_realtime', 'test_enabled',
                     'health_score', 'health_score_sample_count', 'health_score_updated_at'):
            self.assertIn(name, cols)
        self.assertTrue(migrations._backfill_pending(cur, migrations._BF_CHANNEL_ANSWERS))
        conn.close()


class StreamScoreTests(_Case):
    def test_a_fact_about_the_stream_is_blended_into_the_streams_score(self):
        self.observe(self.a)
        stream = self.pc(self.a)
        self.assertIsNotNone(stream.health_score)
        self.assertEqual(stream.health_score_sample_count, 1)
        self.assertAlmostEqual(stream.health_score, self.fresh(self.a).health_score, places=6)
        self.assertIsNone(self.pc(self.solo).health_score)

    def test_one_accounts_failure_moves_its_row_and_not_the_stream(self):
        self.observe(self.a)
        before = self.pc(self.a).health_score
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        stream = self.pc(self.a)
        self.assertAlmostEqual(stream.health_score, before, places=6)
        self.assertEqual(stream.health_score_sample_count, 1)
        self.assertLess(self.fresh(self.b).health_score, before)
        self.assertAlmostEqual(self.fresh(self.a).health_score, before, places=6)

    def test_the_stored_score_is_what_a_replay_of_the_streams_facts_gives(self):
        self.observe(self.a)
        self.observe(self.b)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        stream = self.pc(self.a)
        ledger = stream_ledger(stream.id, self.cfg)
        self.assertEqual([(o.scope, o.channel_id) for o in ledger],
                         [(SCOPE_STREAM, self.a_id), (SCOPE_STREAM, self.b.id)])
        self.assertAlmostEqual(replay(ledger, self.cfg)[0], stream.health_score, places=6)

    def test_a_row_that_replaced_another_row_of_its_stream_replays_the_same_score(self):
        """A row's own score ledger reads the row it replaced through the replacement link,
        not as a copy. The stream's score must not depend on which row was replayed last."""
        from app.database import ChannelReplacement
        from app.health_recompute import recompute_in_place
        self.observe(self.a)
        self.observe(self.a)
        self.observe(self.b)
        db.session.add(ChannelReplacement(
            old_channel_id=self.a_id, new_channel_id=self.b.id, accepted_at=datetime.utcnow(),
            match_kind='manual', health_carried=True, old_name='Harbor News'))
        db.session.commit()
        scores = []
        for row in (self.b, self.a):
            recompute_in_place(self.fresh(row), self.cfg, 'test')
            db.session.commit()
            stream = self.pc(self.a)
            scores.append((round(stream.health_score, 6), stream.health_score_sample_count))
        self.assertEqual(scores[0], scores[1])
        self.assertEqual(scores[0][1], 3)

    def test_resetting_one_row_replays_the_stream(self):
        self.observe(self.a)
        self.observe(self.b)
        apply_rollback(self.fresh(self.a), 'reset', self.cfg)
        db.session.commit()
        stream = self.pc(self.a)
        self.assertIsNone(stream.health_score)
        self.assertEqual(stream.health_score_sample_count, 0)

    def test_an_unconfirmed_failure_counts_for_the_stream_once_it_is_confirmed(self):
        self.observe(self.solo)
        failed = self.observe(self.solo, TEST_STATUS_FAILED, stderr=TIMED_OUT)
        self.assertEqual(failed.scope, SCOPE_UNCONFIRMED)
        before = self.pc(self.solo)
        self.assertEqual(before.health_score_sample_count, 1)
        good = before.health_score
        raise_scope(SOURCE_TEST, failed.id, SCOPE_STREAM, self.cfg)
        db.session.commit()
        after = self.pc(self.solo)
        self.assertEqual(after.health_score_sample_count, 2)
        self.assertLess(after.health_score, good)

    def test_the_channel_page_shows_the_streams_score_and_each_accounts(self):
        self.observe(self.a)
        self.observe(self.b, TEST_STATUS_FAILED, stderr=REFUSED)
        db.session.remove()
        self.a = db.session.get(Channel, self.a_id)
        html = self.t.client.get(f'/channels/{self.a_id}').get_data(as_text=True)
        self.assertIn('Accounts that carry it', html)
        stream = int(round(self.pc(self.a).health_score))
        self.assertIn(f'The stream itself scores <strong>{stream}</strong>', html)
        self.assertIn('data-sort="score"', html)
        self.assertIn('>Health<span class="arr"></span></th>', html)


class DeleteKeepsHistoryTests(_Case):
    def _exclude(self, test):
        db.session.add(ChannelHealthExclusion(channel_id=test.channel_id, source_kind=SOURCE_TEST,
                                              source_id=test.id, action='step_back'))
        db.session.commit()

    def test_what_a_row_saw_of_the_stream_moves_to_a_row_that_stays(self):
        passed = self.observe(self.a)
        refused = self.observe(self.a, TEST_STATUS_FAILED, stderr=REFUSED)
        excluded = self.observe(self.a)
        self._exclude(excluded)
        moved = keep_stream_history([self.a.id])
        db.session.commit()
        self.assertEqual(moved, 2)
        self.assertEqual(db.session.get(ChannelTest, passed.id).channel_id, self.b.id)
        self.assertEqual(db.session.get(ChannelTest, excluded.id).channel_id, self.b.id)
        # The account's own failure is not a fact about the stream and goes with its row.
        self.assertEqual(db.session.get(ChannelTest, refused.id).channel_id, self.a.id)
        # A person's exclusion follows the observation it names.
        self.assertEqual(ChannelHealthExclusion.query.one().channel_id, self.b.id)

    def test_an_observation_event_and_its_exclusion_move_too(self):
        from app.database import CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION
        from app.health_recompute import SOURCE_PLACEHOLDER
        self.observe(self.a)
        stream = ChannelEvent(channel_id=self.a_id, event_type=CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION,
                              detail='clip', extra_data=json.dumps({'quality': 0, 'scope': SCOPE_STREAM}))
        own = ChannelEvent(channel_id=self.a_id, event_type=CHANNEL_PLACEHOLDER_HEALTH_OBSERVATION,
                           detail='clip', extra_data=json.dumps({'quality': 0, 'scope': SCOPE_UNCONFIRMED}))
        db.session.add_all([stream, own])
        db.session.flush()
        db.session.add(ChannelHealthExclusion(channel_id=self.a_id, source_kind=SOURCE_PLACEHOLDER,
                                              source_id=stream.id, action='step_back'))
        db.session.commit()
        stream_id, own_id = stream.id, own.id
        self.assertEqual(keep_stream_history([self.a_id]), 2)      # the pass and the event
        db.session.commit()
        self.assertEqual(db.session.get(ChannelEvent, stream_id).channel_id, self.b.id)
        self.assertEqual(db.session.get(ChannelEvent, own_id).channel_id, self.a_id)
        self.assertEqual(ChannelHealthExclusion.query.one().channel_id, self.b.id)

    def test_it_goes_to_the_copy_the_fold_keeps_among_those_staying(self):
        acct_c = seed.make_account(name='harbor-three')
        c = self.row(acct_c, 'Harbor News UK', SHARED)
        db.session.commit()
        self.recompute()
        passed = self.observe(self.a)
        rows = {r.id: r for r in (self.fresh(self.a), self.fresh(self.b), self.fresh(c))}
        staying = [r for r in rows.values() if r.id != self.a_id]
        kept = [r for r in staying if not r.is_duplicate_loser]
        expected = kept[0].id if kept else min(r.id for r in staying)
        keep_stream_history([self.a_id])
        db.session.commit()
        self.assertEqual(db.session.get(ChannelTest, passed.id).channel_id, expected)

    def test_the_missing_channel_delete_keeps_it(self):
        passed = self.observe(self.a)
        a = self.fresh(self.a)
        a.last_seen_at = datetime.utcnow() - timedelta(days=30)
        self.acct_a.last_sync_at = datetime.utcnow() - timedelta(days=1)
        db.session.commit()
        passed_id, b_id = passed.id, self.b.id
        db.session.remove()
        resp = self.t.client.post('/channels/missing-delete', json={'channel_ids': [self.a_id]})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()['deleted_count'], 1)
        db.session.remove()
        self.assertIsNone(db.session.get(Channel, self.a_id))
        self.assertEqual(db.session.get(ChannelTest, passed_id).channel_id, b_id)

    def test_a_stream_nobody_else_carries_keeps_nothing(self):
        passed = self.observe(self.solo)
        self.assertEqual(keep_stream_history([self.solo.id]), 0)
        self.assertEqual(db.session.get(ChannelTest, passed.id).channel_id, self.solo.id)

    def test_nothing_moves_to_a_row_the_same_delete_takes(self):
        passed = self.observe(self.a)
        self.assertEqual(keep_stream_history([self.a.id], going=[self.a.id, self.b.id]), 0)
        self.assertEqual(db.session.get(ChannelTest, passed.id).channel_id, self.a.id)

    def test_deleting_an_account_keeps_the_streams_score(self):
        self.observe(self.a)
        expected = self.pc(self.a).health_score
        b_id, acct_id = self.b.id, self.acct_a.id
        db.session.remove()
        resp = self.t.client.delete(f'/api/accounts/{acct_id}')
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        db.session.remove()
        b = db.session.get(Channel, b_id)
        self.assertAlmostEqual(b.health_score, expected, places=6)
        stream = db.session.get(ProviderChannel, b.provider_channel_id)
        self.assertAlmostEqual(stream.health_score, expected, places=6)
        self.assertEqual(stream.health_score_sample_count, 1)


if __name__ == '__main__':
    unittest.main()
