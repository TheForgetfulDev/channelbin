"""A sports match is of a provider channel, never of one account's row of it
(dev/changelog/2044, DESIGN-provider-lineups.md 3.2).

Guards dev/docs/BUGS.md 2026-12-15 @ 07:48:13 PM (a deleted row took its stream's matches, and a
one-copy answer kept nothing off a game unless its row was the stream's lead) and the upgrade:
migration 183, its backfill, the fold's merge hook and the readers that turn a match into the
channel rows carrying it.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import channel_avoids, db, sports_match  # noqa: E402
from app import migrations as M  # noqa: E402
from app.database import (  # noqa: E402
    ChannelAvoid, Recording, REC_STATUS_SCHEDULED, SPORTS_MATCH_KIND_CHANNEL_NAME, SPORTS_MATCH_KIND_GUIDE,
    SportsEvent, SportsFollow, SportsLeague, SportsMatch, SportsTeam,
)

NOW = datetime(2099, 11, 8, 15, 0, 0)
KICKOFF = datetime(2099, 11, 8, 18, 0, 0)


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.first = seed.make_account(name='First login')
        self.second = seed.make_account(name='Second login')
        self.league = SportsLeague(tsdb_id=9001, name='Pretend Football League', sport='American Football',
                                   match_terms=json.dumps(['Pretend Football League', 'PFL']))
        db.session.add(self.league)
        for tid, full, nick in ((1, 'Harborview Gulls', 'Gulls'), (2, 'Ironvale Bears', 'Bears')):
            db.session.add(SportsTeam(tsdb_id=tid, full_name=full, names=json.dumps([full, nick]),
                                      city=full[:-len(nick)].strip(), last_looked_up=NOW))
        db.session.flush()
        self.event = SportsEvent(tsdb_id=100, league_id=self.league.id, name='Ironvale Bears vs Harborview Gulls',
                                 home_team_id=2, away_team_id=1, home_name='Ironvale Bears',
                                 away_name='Harborview Gulls', start_at=KICKOFF, local_date=KICKOFF.date())
        db.session.add(self.event)
        db.session.commit()

    def stream(self, name='Local West', other_name=None):
        """One provider channel on both accounts; the first row is the one it shows as."""
        a = seed.make_channel(self.first, name=name)
        b = seed.make_channel(self.second, name=other_name or name)
        seed.one_stream(a, b)
        db.session.commit()
        return a, b

    def run_match(self):
        sports_match.run(now=NOW, pause=0)
        db.session.expire_all()

    def matches(self, **kw):
        return SportsMatch.query.filter_by(event_id=self.event.id, **kw).order_by(SportsMatch.id).all()

    def carrying(self):
        return sports_match.carrying_channel_ids(self.event.id, KICKOFF)


class NameMatchTests(_Case):
    def test_a_stream_named_on_one_accounts_row_is_one_match_that_says_whose_name(self):
        lead, copy_ = self.stream('Spare 4', 'PFL 01: Harborview Gulls at Ironvale Bears')
        self.run_match()
        (m,) = self.matches(kind=SPORTS_MATCH_KIND_CHANNEL_NAME)
        self.assertEqual(m.provider_channel_id, seed.stream_of(lead))
        self.assertEqual(m.channel_id, lead.id, 'shown as the row the channel shows as')
        self.assertEqual(m.program_title, copy_.name)
        self.assertTrue(m.reason.endswith(f'Read from "{copy_.name}", Second login\'s name for this channel.'),
                        m.reason)

    def test_both_rows_naming_the_game_are_one_match_read_from_the_row_it_shows_as(self):
        lead, _copy = self.stream('PFL 01: Harborview Gulls at Ironvale Bears',
                                  'PFL 1 - Harborview Gulls at Ironvale Bears')
        self.run_match()
        (m,) = self.matches(kind=SPORTS_MATCH_KIND_CHANNEL_NAME)
        self.assertEqual(m.program_title, lead.name)
        self.assertNotIn('name for this channel', m.reason)

    def test_a_second_run_changes_nothing(self):
        self.stream('Spare 4', 'PFL 01: Harborview Gulls at Ironvale Bears')
        self.run_match()
        (first,) = self.matches()
        reason = first.reason
        self.run_match()
        (again,) = self.matches()
        self.assertEqual((again.id, again.reason), (first.id, reason))

    def test_every_account_carrying_the_stream_is_offered_for_a_name_match(self):
        lead, copy_ = self.stream('Spare 4', 'PFL 01: Harborview Gulls at Ironvale Bears')
        self.run_match()
        rows = sports_match.name_rows(self.event.id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(sorted(c['channel_id'] for c in rows[0]['copies']), sorted([lead.id, copy_.id]))
        self.assertEqual(sports_match.name_games(self.first.id, NOW), {}, 'nothing is followed yet')
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))
        db.session.commit()
        self.assertEqual(sports_match.name_games(self.first.id, NOW), {self.event.id: {lead.id}},
                         'the account\'s own row, though the name read was the other account\'s')
        self.assertEqual(sports_match.name_games(self.second.id, NOW), {self.event.id: {copy_.id}})


class AnswerTests(_Case):
    def setUp(self):
        super().setUp()
        self.lead, self.copy = self.stream()
        self.match = seed.make_guide_match(self.event, self.lead, title='PFL Football')
        db.session.commit()

    def keep(self, ch, reach):
        (ans,) = channel_avoids.keep([ch.id], channel_avoids.AVOID_GAME, reach, channel_avoids.REASON_PICTURE,
                                     '', channel_avoids.SOURCE_REMOVE, event_id=self.event.id)
        db.session.commit()
        return ans

    def test_a_one_copy_answer_takes_its_row_out_and_shows_under_removed(self):
        ans = self.keep(self.copy, channel_avoids.REACH_ONE)
        self.assertEqual(self.carrying(), {self.lead.id})
        self.assertEqual([w[1] for w in sports_match.listing_windows([self.event.id], NOW)[self.event.id]],
                         [self.lead.id])
        view = sports_match.listing_sections(self.event.id, None, False, now=NOW)
        self.assertEqual(view['every'], 1, 'the channel still lists the game through its other row')
        (removed,) = view['removed']
        self.assertEqual((removed['answer_id'], [c['channel_id'] for c in removed['copies']]),
                         (ans.id, [self.copy.id]))
        self.assertEqual(sports_match.game_counts([self.event.id], NOW)[self.event.id]['carrying'], 1)

    def test_the_matcher_takes_a_rejection_back_once_another_row_joins_the_stream(self):
        alone = seed.make_channel(self.first, name='Local East')
        m = seed.make_guide_match(self.event, alone, title='PFL: Harborview Gulls at Ironvale Bears')
        db.session.commit()
        ans = self.keep(alone, channel_avoids.REACH_ONE)
        db.session.expire_all()
        self.assertEqual(db.session.get(SportsMatch, m.id).avoid_id, ans.id)
        joined = seed.make_channel(self.second, name='Local East')
        seed.one_stream(alone, joined)
        db.session.commit()
        self.run_match()
        got = db.session.get(SportsMatch, m.id)
        self.assertEqual((got.rejected_at, got.avoid_id), (None, None))
        self.assertIn(joined.id, self.carrying())
        self.assertNotIn(alone.id, self.carrying())

    def test_an_every_copy_answer_rejects_the_match_whichever_row_it_was_set_on(self):
        ans = self.keep(self.copy, channel_avoids.REACH_STREAM)
        db.session.expire_all()
        self.assertEqual(db.session.get(SportsMatch, self.match.id).avoid_id, ans.id)
        self.assertEqual(self.carrying(), set())
        self.assertEqual(channel_avoids.covered([self.event.id]),
                         {self.event.id: {seed.stream_of(self.lead): ans.id}})


class DeleteTests(_Case):
    def test_deleting_one_accounts_row_keeps_the_match_and_the_last_row_takes_it(self):
        from app.database import detach_channel_references
        from app.database import Channel
        lead, copy_ = self.stream()
        m_id = seed.make_guide_match(self.event, lead, title='PFL Football').id
        db.session.commit()
        detach_channel_references([lead.id])
        Channel.query.filter_by(id=lead.id).delete()
        db.session.commit()
        self.assertIsNotNone(db.session.get(SportsMatch, m_id))
        detach_channel_references([copy_.id])
        db.session.commit()
        db.session.expire_all()
        self.assertIsNone(db.session.get(SportsMatch, m_id))


class MergeHookTests(_Case):
    def _match(self, ch, kind=SPORTS_MATCH_KIND_GUIDE, **kw):
        row = dict(event_id=self.event.id, provider_channel_id=seed.stream_of(ch), kind=kind, strength='strong',
                   airing='first', reason='seeded', first_seen=NOW, last_seen=NOW)
        if kind == SPORTS_MATCH_KIND_GUIDE:
            row.update(program_start_time=KICKOFF, program_stop_time=KICKOFF + timedelta(hours=3),
                       title_key='pfl football')
        row.update(kw)
        m = SportsMatch(**row)
        db.session.add(m)
        db.session.flush()
        return m

    def test_a_merged_channels_matches_move_and_the_same_match_folds(self):
        a = seed.make_channel(self.first, name='A')
        b = seed.make_channel(self.second, name='B')
        early, late = NOW - timedelta(days=2), NOW - timedelta(days=1)
        same_a = self._match(a, first_seen=early, rejected_at=late)
        same_b = self._match(b, first_seen=late)
        only_a = self._match(a, kind=SPORTS_MATCH_KIND_CHANNEL_NAME)
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, channel_id=b.id, name='Game')
        rec.source_provider_channel_id = seed.stream_of(a)
        db.session.commit()
        old, new = seed.stream_of(a), seed.stream_of(b)
        ids = (same_a.id, same_b.id, only_a.id, rec.id)
        sports_match.provider_channels_changed({old: new}, ())
        db.session.commit()
        db.session.expire_all()
        self.assertIsNone(db.session.get(SportsMatch, ids[0]))
        kept = db.session.get(SportsMatch, ids[1])
        self.assertEqual((kept.first_seen, kept.rejected_at), (early, late),
                         'the earlier sighting and a person\'s wrong match are kept')
        self.assertEqual(db.session.get(SportsMatch, ids[2]).provider_channel_id, new)
        self.assertEqual(db.session.get(Recording, ids[3]).source_provider_channel_id, new)

    def test_a_removed_channels_matches_go(self):
        a = seed.make_channel(self.first, name='A')
        m_id = self._match(a).id
        db.session.commit()
        sports_match.provider_channels_changed({}, [seed.stream_of(a)])
        db.session.commit()
        self.assertIsNone(db.session.get(SportsMatch, m_id))


_OLD_TABLE = """
    CREATE TABLE sports_matches (
        id INTEGER NOT NULL PRIMARY KEY, event_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
        kind VARCHAR(16) NOT NULL, program_start_time DATETIME, program_stop_time DATETIME,
        title_key VARCHAR(512), episode_key VARCHAR(512) NOT NULL DEFAULT '', program_title VARCHAR(512),
        program_sub_title VARCHAR(512), strength VARCHAR(8) NOT NULL, airing VARCHAR(8) NOT NULL,
        reason TEXT NOT NULL, first_seen DATETIME, last_seen DATETIME, gone_since DATETIME,
        rejected_at DATETIME, avoid_id INTEGER)"""


class M183StepTests(unittest.TestCase):
    def _old(self, td):
        conn = sqlite3.connect(os.path.join(td, 'scratch.db'))
        cur = conn.cursor()
        cur.execute(_OLD_TABLE)
        cur.execute("CREATE UNIQUE INDEX uq_sports_matches_guide ON sports_matches "
                    "(event_id, channel_id, program_start_time, title_key) WHERE kind = 'guide'")
        cur.execute('CREATE INDEX ix_sports_matches_channel ON sports_matches (channel_id)')
        cur.execute('CREATE TABLE recordings (id INTEGER PRIMARY KEY, source_channel_id INTEGER)')
        cur.execute("INSERT INTO sports_matches (id, event_id, channel_id, kind, strength, airing, reason) "
                    "VALUES (7, 1, 5, 'channel_name', 'strong', 'first', 'x')")
        conn.commit()
        return conn, cur

    def test_it_keeps_the_old_rows_aside_registers_the_backfill_and_is_rerunnable(self):
        with tempfile.TemporaryDirectory() as td:
            conn, cur = self._old(td)
            M._m183_sports_match_channels(conn, cur)
            M._m183_sports_match_channels(conn, cur)
            cols = {r[1] for r in cur.execute('PRAGMA table_info(sports_matches)')}
            self.assertIn('provider_channel_id', cols)
            self.assertNotIn('channel_id', cols)
            self.assertEqual(cur.execute('SELECT COUNT(*) FROM sports_matches').fetchone()[0], 0)
            self.assertEqual(cur.execute(f'SELECT id, channel_id FROM {M.SPORTS_MATCHES_BEFORE_183}').fetchall(),
                             [(7, 5)])
            self.assertIn('source_provider_channel_id',
                          {r[1] for r in cur.execute('PRAGMA table_info(recordings)')})
            self.assertTrue(M._backfill_pending(cur, M._BF_SPORTS_MATCH_CHANNELS))
            indexes = {r[1] for r in cur.execute("SELECT type, name FROM sqlite_master WHERE type='index'")}
            self.assertLessEqual({'uq_sports_matches_guide', 'uq_sports_matches_channel',
                                  'ix_sports_matches_provider_channel', 'ix_sports_matches_avoid'}, indexes)
            self.assertNotIn('ix_sports_matches_channel', indexes)
            conn.close()


class BackfillTests(_Case):
    """The kept table's rows land on their provider channel, one stream's copies folded."""

    def _owe(self, rows):
        from sqlalchemy import text
        db.session.execute(text(_OLD_TABLE.replace('sports_matches', M.SPORTS_MATCHES_BEFORE_183)))
        for row in rows:
            base = dict(kind='guide', program_start_time=str(KICKOFF), program_stop_time=None, title_key='pfl football',
                        episode_key='', program_title='PFL Football', program_sub_title=None, strength='strong',
                        airing='first', reason='old', first_seen=str(NOW), last_seen=str(NOW), gone_since=None,
                        rejected_at=None, avoid_id=None, event_id=self.event.id)
            base.update(row)
            cols = ', '.join(base)
            db.session.execute(text(f'INSERT INTO {M.SPORTS_MATCHES_BEFORE_183} ({cols}) '
                                    f'VALUES ({", ".join(":" + c for c in base)})'), base)
        db.session.execute(text('CREATE TABLE IF NOT EXISTS migration_backfills '
                                '(name TEXT PRIMARY KEY, registered_at TEXT, completed_at TEXT)'))
        db.session.execute(text('INSERT OR REPLACE INTO migration_backfills (name, registered_at, completed_at) '
                                'VALUES (:n, :t, NULL)'), {'n': M._BF_SPORTS_MATCH_CHANNELS, 't': str(NOW)})
        db.session.commit()

    def test_copies_fold_a_rejection_is_kept_a_gone_row_is_left_out_and_a_source_moves(self):
        lead, copy_ = self.stream()
        alone = seed.make_channel(self.first, name='Alone')
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, channel_id=copy_.id, name='Game')
        rec.legacy_source_channel_id = copy_.id
        db.session.commit()
        early, marked = str(NOW - timedelta(days=3)), str(NOW - timedelta(days=1))
        self._owe([
            dict(id=11, channel_id=copy_.id, first_seen=early, gone_since=marked, rejected_at=marked, avoid_id=None),
            dict(id=12, channel_id=lead.id),
            dict(id=13, channel_id=alone.id, kind='channel_name', program_title='Alone'),
            dict(id=14, channel_id=987654),
        ])
        self.assertTrue(M.obligation_pending(M._BF_SPORTS_MATCH_CHANNELS))
        with self.assertLogs('app.sports_match', 'INFO') as logs:
            sports_match.backfill_provider_channels()
        db.session.expire_all()
        self.assertFalse(M.obligation_pending(M._BF_SPORTS_MATCH_CHANNELS))
        got = {m.id: m for m in SportsMatch.query.all()}
        self.assertEqual(set(got), {12, 13})
        folded = got[12]
        self.assertEqual(folded.provider_channel_id, seed.stream_of(lead))
        self.assertIsNone(folded.gone_since, 'still listed on one copy is still listed')
        self.assertEqual(str(folded.first_seen), early)
        self.assertEqual(str(folded.rejected_at), marked, 'a wrong match on either copy is the channel\'s')
        self.assertEqual(got[13].provider_channel_id, seed.stream_of(alone))
        self.assertEqual(db.session.get(Recording, rec.id).source_provider_channel_id, seed.stream_of(copy_))
        text = ' '.join(logs.output)
        self.assertIn('4 match(es) moved onto their provider channel: 1 were a copy', text)
        self.assertIn('1 named a row that is gone', text)
        self.assertIn('marked a wrong match on one account\'s copy', text)
        from sqlalchemy import text as sql
        self.assertIsNone(db.session.execute(sql(
            "SELECT 1 FROM sqlite_master WHERE name = :n"), {'n': M.SPORTS_MATCHES_BEFORE_183}).fetchone())

    def test_with_nothing_owed_it_touches_nothing(self):
        lead, _copy = self.stream()
        m_id = seed.make_guide_match(self.event, lead, title='PFL Football').id
        db.session.commit()
        sports_match.backfill_provider_channels()
        self.assertIsNotNone(db.session.get(SportsMatch, m_id))


class ModelTests(_Case):
    def test_a_match_cannot_be_made_on_a_channel_row(self):
        with self.assertRaises(TypeError):
            SportsMatch(event_id=self.event.id, channel_id=1, kind=SPORTS_MATCH_KIND_GUIDE)


class WiringTests(_Case):
    def test_the_folds_recompute_hands_a_merge_to_the_matches(self):
        from unittest import mock
        from app import duplicate_streams, provider_channels
        stats = {'created': 0, 'rekeyed': 0, 'merged': 1, 'rows': 0, 'merges': {5: 6}, 'removed_ids': [7]}
        with mock.patch.object(provider_channels, 'assign', return_value=stats), \
                mock.patch.object(sports_match, 'provider_channels_changed') as hook:
            duplicate_streams.recompute()
        db.session.rollback()
        hook.assert_called_once_with({5: 6}, [7])

    def test_startup_runs_the_backfill(self):
        from unittest import mock
        with mock.patch.object(sports_match, 'backfill_provider_channels') as backfill:
            t = make_test_app(csrf=False)
            self.addCleanup(t.cleanup)
        backfill.assert_called_once_with()

    def test_an_answer_given_after_the_runs_read_is_not_taken_back(self):
        """A run reads the answers once, before its pauses; an answer kept since rejected its
        match itself and is not among the ones the run may take back."""
        lead, _copy = self.stream()
        m = seed.make_guide_match(self.event, lead, title='PFL Football')
        db.session.commit()
        read_before = channel_avoids.covered([self.event.id])
        (ans,) = channel_avoids.keep([lead.id], channel_avoids.AVOID_GAME, channel_avoids.REACH_STREAM,
                                     channel_avoids.REASON_LANGUAGE, '', channel_avoids.SOURCE_REMOVE,
                                     event_id=self.event.id)
        db.session.commit()
        m = db.session.get(SportsMatch, m.id)
        sports_match._apply_answer(m, read_before, NOW)
        self.assertEqual(m.avoid_id, ans.id)
        sports_match._apply_answer(m, channel_avoids.covered([self.event.id]), NOW)
        self.assertEqual(m.avoid_id, ans.id)
        db.session.delete(db.session.get(ChannelAvoid, ans.id))
        db.session.flush()
        gone = channel_avoids.covered([self.event.id])
        gone.answers = frozenset({ans.id})
        sports_match._apply_answer(m, gone, NOW)
        self.assertEqual((m.rejected_at, m.avoid_id), (None, None))


if __name__ == '__main__':
    unittest.main()
