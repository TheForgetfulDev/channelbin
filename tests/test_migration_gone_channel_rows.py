"""Migration 193 clears a channel id no channel has from the history rows that kept one.
Throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_migration_gone_channel_rows

dev/docs/BUGS.md 2026-11-15 (dev/changelog/1569, 1594): channels.id is re-issued, so a history
row still naming a deleted channel reads as the next channel given that id. The deletes clear
the id now; this is the repair of the rows written before they did (dev/changelog/2147).
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import migrations  # noqa: E402
from app.database import CHANNEL_NEEDING_STATUSES  # noqa: E402

LINKS = ('recording_segments', 'channel_group_events', 'rule_matches', 'output_feed_plays',
         'output_feed_play_stretches', 'epg_scan_schedule_channels')


class GoneChannelRowsTests(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.conn = sqlite3.connect(os.path.join(tmp, 'm193.db'))
        self.addCleanup(self.conn.close)
        self.cur = self.conn.cursor()
        self.cur.execute('CREATE TABLE channels (id INTEGER PRIMARY KEY)')
        self.cur.execute('CREATE TABLE recordings (id INTEGER PRIMARY KEY, status TEXT, '
                         'channel_id INTEGER)')
        for table in LINKS:
            self.cur.execute(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY, '
                             'recording_id INTEGER, channel_id INTEGER)')
        self.cur.execute('INSERT INTO channels (id) VALUES (1)')
        # Recording 1 is finished, 2 is still to start; both name channel 99, which is gone.
        self.cur.executemany('INSERT INTO recordings VALUES (?, ?, ?)',
                             [(1, 'COMPLETED', 99), (2, 'SCHEDULED', 99), (3, 'COMPLETED', 1)])
        for table in LINKS:
            self.cur.executemany(
                f'INSERT INTO {table} (id, recording_id, channel_id) VALUES (?, ?, ?)',
                [(1, 1, 99), (2, 2, 99), (3, 3, 1), (4, None, 99), (5, None, None)])
        self.conn.commit()

    def run_step(self):
        migrations._m193_rows_naming_gone_channels(self.conn, self.cur)

    def links(self, table):
        return dict(self.cur.execute(f'SELECT id, channel_id FROM {table}'))

    def test_a_finished_recording_loses_the_id_and_one_still_to_finish_keeps_it(self):
        self.run_step()
        self.assertEqual(self.links('recordings'), {1: None, 2: 99, 3: 1})

    def test_a_segment_and_a_rule_pick_follow_their_recording(self):
        self.run_step()
        for table in ('recording_segments', 'rule_matches'):
            # Row 4 has no recording: a rule pick may (a pick never recorded), a segment
            # never does, and the delete's own statement leaves such a segment too.
            want = {1: None, 2: 99, 3: 1, 4: None if table == 'rule_matches' else 99, 5: None}
            self.assertEqual(self.links(table), want, table)

    def test_a_link_that_only_names_the_channel_is_cleared_and_the_row_kept(self):
        self.run_step()
        for table in ('channel_group_events', 'output_feed_plays', 'output_feed_play_stretches'):
            self.assertEqual(self.links(table), {1: None, 2: None, 3: 1, 4: None, 5: None}, table)

    def test_a_similarity_scan_row_of_a_gone_channel_is_deleted(self):
        self.run_step()
        self.assertEqual(self.links('epg_scan_schedule_channels'), {3: 1, 5: None})

    def test_a_second_run_changes_nothing(self):
        self.run_step()
        before = {t: self.links(t) for t in LINKS + ('recordings',)}
        self.run_step()
        self.assertEqual({t: self.links(t) for t in LINKS + ('recordings',)}, before)

    def test_a_database_without_the_tables_is_left_alone(self):
        for table in LINKS:
            self.cur.execute(f'DROP TABLE {table}')
        self.run_step()
        self.assertEqual(self.links('recordings'), {1: None, 2: 99, 3: 1})

    def test_the_step_names_every_status_that_still_needs_its_row(self):
        for status in CHANNEL_NEEDING_STATUSES:
            self.assertIn(f"'{status}'", migrations._M193_LIVE)

    def test_it_is_step_193(self):
        self.assertIn(193, [v for v, _d, _f in migrations.SCHEMA_MIGRATIONS])


if __name__ == '__main__':
    unittest.main()
