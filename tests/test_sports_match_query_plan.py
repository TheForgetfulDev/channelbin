"""The sports match readers start from the matches, never from every visible channel
(app/sports_match.py::_offered). Throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_sports_match_query_plan
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import event  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402

from app import db, sports_match  # noqa: E402
from app.database import Channel  # noqa: E402


class OfferedFilterPlanTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-11-10 11:37 AM: a league's page took 1.4 s to render because the hidden-channel
    filter let SQLite drive game_counts() and name_counts() from ix_channels_standing, walking every
    visible channel (~200,000 on the dev box) instead of the few matches for the page's events. The
    plan comes from the schema with no table statistics, so an empty test database gets the same one
    once the event list is as long as a league page's (it flips between 3 and 10 events here)."""

    EVENTS = list(range(1, 61))

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)

    def _plan(self, run) -> list:
        seen = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            seen.append((statement, parameters))
        event.listen(Engine, 'before_cursor_execute', capture)
        try:
            run()
        finally:
            event.remove(Engine, 'before_cursor_execute', capture)
        statement, parameters = next(s for s in reversed(seen) if 'channels' in s[0])
        with db.engine.connect() as conn:
            rows = conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, parameters).fetchall()
        return [r[-1] for r in rows]

    def assert_not_driven_by_channels(self, plan):
        self.assertFalse([step for step in plan if 'ix_channels_standing' in step], plan)
        self.assertNotRegex(plan[0], r'\bchannels\b', plan)

    def test_game_counts_starts_from_the_matches(self):
        self.assert_not_driven_by_channels(self._plan(lambda: sports_match.game_counts(self.EVENTS)))

    def test_name_counts_starts_from_the_matches(self):
        self.assert_not_driven_by_channels(self._plan(lambda: sports_match.name_counts(self.EVENTS)))

    def test_a_channel_id_lookup_uses_the_primary_key(self):
        plan = self._plan(lambda: db.session.query(Channel.id).filter(
            Channel.id.in_([1, 2, 3]), sports_match._offered()).all())
        self.assertFalse([step for step in plan if 'ix_channels_standing' in step], plan)
        self.assertIn('PRIMARY KEY', plan[0])


class PairReadPlanTests(unittest.TestCase):
    """The run's one read of the listings that may name a game by its two teams alone
    (sports_match.PairListings, dev/changelog/2083) is bounded by the start_time index, as every
    league's own read is: over prod's 1.4 million listings it reads about 460,000 in 2 seconds."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)

    def test_the_grouped_read_starts_from_the_start_time_index(self):
        from datetime import datetime
        seen = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            seen.append((statement, parameters))
        event.listen(Engine, 'before_cursor_execute', capture)
        try:
            sports_match.PairListings(datetime(2099, 11, 8)).rows(datetime(2099, 11, 8), datetime(2099, 11, 9))
        finally:
            event.remove(Engine, 'before_cursor_execute', capture)
        statement, parameters = next(s for s in seen if 'group_concat' in s[0])
        with db.engine.connect() as conn:
            plan = [r[-1] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, parameters).fetchall()]
        self.assertTrue([step for step in plan if 'ix_epg_entries_start_stop' in step and 'start_time>?' in step], plan)

    def test_a_sources_read_starts_from_the_source_index(self):
        """source_games() reads one source's listings from either table; its pair read searches the
        source's index, as its own league read does, and never scans the table."""
        from datetime import datetime
        from app.database import EPGEntry, EpgAlternateEntry
        now = datetime(2099, 11, 8)
        for model in (EPGEntry, EpgAlternateEntry):
            seen = []

            def capture(conn, cursor, statement, parameters, context, executemany):
                seen.append((statement, parameters))
            scope = (model.provider_channel_id.in_([1, 2, 3]), model.source_id == 1)
            event.listen(Engine, 'before_cursor_execute', capture)
            try:
                sports_match.PairListings(now, model, scope).rows(now, datetime(2099, 11, 9))
            finally:
                event.remove(Engine, 'before_cursor_execute', capture)
            statement, parameters = next(s for s in seen if 'group_concat' in s[0])
            with db.engine.connect() as conn:
                plan = [r[-1] for r in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, parameters).fetchall()]
            self.assertTrue([step for step in plan if step.startswith('SEARCH') and 'source_id=?' in step], plan)
            self.assertFalse([step for step in plan if step.startswith('SCAN')], plan)


if __name__ == '__main__':
    unittest.main()
