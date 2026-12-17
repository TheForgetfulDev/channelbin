"""The Accounts page's guide counts start from the few channels that have a guide, never from
every channel row of every account. Throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_accounts_guide_count_plan

dev/docs/BUGS.md 2026-12-16 @ 08:22:45 PM: once a guide became the provider channel's, the
count of channels by guide source and the count of continued stretches each read all 298,040
channel rows of prod's six accounts through the account index (about 140 ms each, 280 of the
page's 365 ms of SQL). A plan comes from the schema with no table statistics, so an empty test
database gets the same one prod did.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import event  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support.iocount import all_engines  # noqa: E402
from tests.support.seed import make_account, make_channel  # noqa: E402

from app import db  # noqa: E402
from app import epg_sources as es  # noqa: E402


class GuideCountPlanTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.accounts = [make_account(name=f'Account {n}') for n in range(3)]
        for acc in self.accounts:
            for c in range(3):
                make_channel(acc, name=f'{acc.name} C{c}')
        db.session.commit()
        self.ids = [a.id for a in self.accounts]

    def _first_steps(self, run):
        """[(statement, the plan's first step)] for every SELECT `run` makes; the first step
        is the table the statement starts from."""
        seen = []

        def grab(conn, cursor, statement, params, context, executemany):
            if statement.lstrip().upper().startswith('SELECT') and not executemany:
                seen.append((statement, params))
        engines = all_engines()
        for engine in engines:
            event.listen(engine, 'before_cursor_execute', grab)
        try:
            run()
        finally:
            for engine in engines:
                event.remove(engine, 'before_cursor_execute', grab)
        self.assertTrue(seen)
        raw = db.engine.raw_connection()
        try:
            cur = raw.cursor()
            return [(s, cur.execute('EXPLAIN QUERY PLAN ' + s, p).fetchall()[0][-1])
                    for s, p in seen]
        finally:
            raw.close()

    def assert_not_from_channels(self, steps):
        for statement, first in steps:
            self.assertFalse(first.startswith(('SEARCH channels ', 'SCAN channels ')),
                             f'{first}\n{statement}')

    def test_the_counts_by_guide_source_start_from_the_guided_channels(self):
        steps = self._first_steps(lambda: es.active_counts_by_accounts(self.ids))
        self.assert_not_from_channels(steps)

    def test_one_account_s_count_starts_from_its_own_rows(self):
        """The other side of the choice: one account's rows are fewer than every guided
        channel's, so its count keeps the account index (6 ms against 16 on prod's data)."""
        steps = self._first_steps(lambda: es.active_counts_by_account(self.ids[0]))
        self.assertTrue(all(first.startswith('SEARCH channels USING') and 'account_id=?' in first
                            for _s, first in steps), steps)

    def test_the_continued_stretches_start_from_the_stretches(self):
        steps = self._first_steps(lambda: es.filled_counts_by_accounts(self.ids))
        self.assert_not_from_channels(steps)


if __name__ == '__main__':
    unittest.main()
