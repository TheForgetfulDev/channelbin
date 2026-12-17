"""Reading channel group members starts from the members, never from every provider channel or
every channel row. Throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_group_member_query_plan

dev/docs/BUGS.md 2026-12-16 @ 07:53:24 PM: the Home page took three times as long once a group
member became a provider channel. A member's `channel` was a joined load through
provider_channels, a nested LEFT JOIN that SQLite materialized by scanning every provider channel
(450 ms on 183k), and the account numbers' membership counts started from all 298k channel rows
because the join key is indexed on both tables. A plan comes from the schema with no table
statistics, so an empty test database gets the same one prod did.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import event  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support.iocount import all_engines  # noqa: E402
from tests.support.seed import make_account, make_channel, make_group  # noqa: E402

from app import account_stats, channel_groups, db  # noqa: E402
from app.config import load_config  # noqa: E402


class GroupMemberPlanTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.accounts = [make_account(name=f'Account {n}') for n in range(3)]
        for g in range(4):
            members = [make_channel(acc, name=f'G{g} C{c}')
                       for acc in self.accounts for c in range(3)]
            make_group(name=f'Group {g}', members=members)
        db.session.commit()

    def _plans(self, run):
        """[(statement, [plan step])] for every SELECT `run` makes that reads the members."""
        seen = []

        def grab(conn, cursor, statement, params, context, executemany):
            if 'channel_group_members' in statement and not executemany:
                seen.append((statement, params))
        engines = all_engines()
        for engine in engines:
            event.listen(engine, 'before_cursor_execute', grab)
        try:
            run()
        finally:
            for engine in engines:
                event.remove(engine, 'before_cursor_execute', grab)
        raw = db.engine.raw_connection()
        try:
            cur = raw.cursor()
            return [(s, [r[-1] for r in cur.execute('EXPLAIN QUERY PLAN ' + s, p).fetchall()])
                    for s, p in seen if s.lstrip().upper().startswith('SELECT')]
        finally:
            raw.close()

    def assert_no_scan_of(self, table, plans):
        self.assertTrue(plans)
        for statement, plan in plans:
            scans = [step for step in plan if step.startswith(f'SCAN {table}')
                     or step.startswith(f'SCAN {table}_')]
            self.assertFalse(scans, f'{plan}\n{statement}')

    def test_loading_several_groups_members_reads_no_provider_channel_but_theirs(self):
        plans = self._plans(channel_groups.guide_groups_missing_recording_member)
        self.assert_no_scan_of('provider_channels', plans)
        for statement, plan in plans:
            self.assertFalse([step for step in plan if step.startswith('MATERIALIZE')],
                             f'{plan}\n{statement}')

    def test_the_account_numbers_reach_channels_from_the_members(self):
        cfg = load_config()
        ids = [a.id for a in self.accounts]
        self.assert_no_scan_of('channels', self._plans(
            lambda: account_stats.current_stats(ids, cfg)))

    def test_guide_scope_reaches_channels_from_the_members(self):
        ids = [a.id for a in self.accounts]
        self.assert_no_scan_of('channels', self._plans(lambda: account_stats.guide_counts(ids)))


if __name__ == '__main__':
    unittest.main()
