"""Migration 188 widens ix_channels_standing with the lineup columns, once. Throwaway temp
SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_standing_index_migration

dev/docs/BUGS.md 2026-12-16 @ 08:22:45 PM: once an owner had a lineup, the Channels search's
standing breakdown read lineup_place and stream_carried, which the index did not hold, so every
Channels search scanned the table (`channels counts no-q` 127 ms against 76 with them held).
StandingIndexCoverageTests holds the model's column list; this holds the upgrade to it.
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import migrations  # noqa: E402

WIDE = ['hidden', 'in_guide', 'url_normalizable', 'account_id', 'health_score',
        'is_duplicate_loser', 'lineup_place', 'stream_carried', 'provider_channel_id']


class StandingIndexMigrationTests(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.conn = sqlite3.connect(os.path.join(tmp, 'm188.db'))
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor()

    def columns(self):
        return [r[2] for r in self.cur.execute("PRAGMA index_info('ix_channels_standing')")]

    def make_channels(self, lineup_columns=True):
        extra = (', lineup_place INTEGER NOT NULL DEFAULT 0, stream_carried BOOLEAN NOT NULL '
                 'DEFAULT 1, provider_channel_id INTEGER' if lineup_columns else '')
        self.cur.execute('CREATE TABLE channels (id INTEGER PRIMARY KEY, hidden BOOLEAN, '
                         'in_guide BOOLEAN, url_normalizable BOOLEAN, account_id INTEGER, '
                         f'health_score FLOAT, is_duplicate_loser BOOLEAN{extra})')
        self.cur.execute('CREATE INDEX ix_channels_standing ON channels (hidden, in_guide, '
                         'url_normalizable, account_id, health_score, is_duplicate_loser)')
        self.conn.commit()

    def test_the_narrow_index_is_rebuilt_with_the_lineup_columns(self):
        self.make_channels()
        migrations._m188_standing_index_lineups(self.conn, self.cur)
        self.assertEqual(self.columns(), WIDE)

    def test_a_second_run_leaves_the_wide_index_alone(self):
        self.make_channels()
        migrations._m188_standing_index_lineups(self.conn, self.cur)
        before = self.cur.execute("SELECT rootpage FROM sqlite_master "
                                  "WHERE name = 'ix_channels_standing'").fetchone()
        migrations._m188_standing_index_lineups(self.conn, self.cur)
        after = self.cur.execute("SELECT rootpage FROM sqlite_master "
                                 "WHERE name = 'ix_channels_standing'").fetchone()
        self.assertEqual((self.columns(), after), (WIDE, before))

    def test_a_table_without_the_lineup_columns_is_left_as_it_is(self):
        self.make_channels(lineup_columns=False)
        migrations._m188_standing_index_lineups(self.conn, self.cur)
        self.assertEqual(self.columns(), WIDE[:6])

    def test_it_is_step_188(self):
        steps = {n: fn for n, _label, fn in migrations.SCHEMA_MIGRATIONS}
        self.assertIs(steps[188], migrations._m188_standing_index_lineups)


if __name__ == '__main__':
    unittest.main()
