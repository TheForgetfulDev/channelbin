"""The TV Guide owns its health check itself (dev/changelog/2259).

Until migration 199 the check hung on a channel group with no members, which every list of
groups had to leave out. These hold the owner kind, the page's address, and the upgrade: the job
row keeps its id, its schedule, its tests and its run history, and a run stopped partway leaves
the database as it was.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import url_for  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import check_owner, db  # noqa: E402
from app import migrations as M  # noqa: E402
from app.channel_groups import SYSTEM_CHECK_NAME  # noqa: E402
from app.database import Channel, ChannelGroup, OnDemandTestJob  # noqa: E402


class OwnerTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.job = check_owner.guide_job()

    def tearDown(self):
        self.t.cleanup()

    def test_the_guide_is_an_owner_of_its_own(self):
        self.assertEqual(check_owner.kind(self.job), check_owner.OWNER_GUIDE)
        self.assertEqual((self.job.group_id, self.job.output_category_id), (None, None))
        self.assertEqual(check_owner.owner_name(self.job), SYSTEM_CHECK_NAME)
        self.assertEqual(ChannelGroup.query.count(), 0)

    def test_its_page_path_is_its_pages_route_and_the_check_url_goes_there(self):
        with self.t.app.test_request_context():
            self.assertEqual(check_owner.page(self.job), url_for('channels.channels_health_checks_guide'))
        resp = self.t.client.get(f'/channels/health-checks/{self.job.id}')
        self.assertEqual(resp.headers['Location'], check_owner.GUIDE_PAGE)
        self.assertEqual(self.t.client.get(check_owner.GUIDE_PAGE).status_code, 200)

    def test_its_page_names_no_group_to_its_script(self):
        body = self.t.client.get(check_owner.GUIDE_PAGE).get_data(as_text=True)
        self.assertIn('groupId: null,', body)
        self.assertIn('rowsUrl: "/api/channels/health-checks/guide/rows",', body)
        self.assertIn('missingScope: {"check": "guide"},', body)

    def test_the_rows_are_what_the_check_tests(self):
        acc = seed.make_account()
        on = seed.make_channel(acc, name='In the guide', in_guide=True)
        off = seed.make_channel(acc, name='Not tested', in_guide=True, test_enabled=False)
        seed.make_channel(acc, name='Elsewhere')
        db.session.commit()
        data = self.t.client.get('/api/channels/health-checks/guide/rows').get_json()
        self.assertEqual({r['channel_id']: r['disabled'] for r in data['rows']}, {on.id: False, off.id: True})
        self.assertEqual([c.id for c in check_owner.run_channels(self.job)], [on.id])

    def test_its_channels_are_not_edited_through_the_group_routes(self):
        resp = self.t.client.post(f'/api/channel-tests/on-demand/{self.job.id}/remove-duplicates',
                                  json={'groups': []})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('manage channels from the guide instead', resp.get_json()['error'])

    def test_missing_channels_are_scoped_to_what_the_check_tests(self):
        """With no scope the same request deletes every missing channel on every account, so
        each half has a missing channel outside the guide that it must leave alone."""
        acc = seed.make_account()
        now = datetime.utcnow()
        acc.last_sync_at = now - timedelta(days=1)
        shown = seed.make_channel(acc, name='In the guide', in_guide=True)
        outside = seed.make_channel(acc, name='Elsewhere')
        for ch in (shown, outside):
            ch.last_seen_at = now - timedelta(days=30)
        db.session.commit()
        outside_id = outside.id
        everything = self.t.client.get('/api/channels/missing-delete-preview').get_json()
        self.assertEqual(everything['eligible_count'], 1, 'the channel outside the guide is deletable')
        data = self.t.client.get('/api/channels/missing-delete-preview?check=guide').get_json()
        self.assertEqual(data['eligible_count'], 0)
        self.assertEqual(data['blocked_inuse_count'], 1, 'the guide channel is in use')
        self.assertIsNone(data['search_url'])
        resp = self.t.client.post('/channels/missing-delete', json={'check': 'guide'})
        self.assertEqual(resp.status_code, 200)
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(Channel, outside_id))

    def test_a_check_it_does_not_know_is_refused_not_widened(self):
        self.assertEqual(self.t.client.get('/api/channels/missing-delete-preview?check=x').status_code, 400)
        self.assertEqual(self.t.client.post('/channels/missing-delete', json={'check': 'x'}).status_code, 400)

    def test_its_name_is_refused_without_naming_a_group(self):
        resp = self.t.client.post('/api/channel-groups', json={'name': 'tv guide HEALTH check', 'channel_ids': []})
        self.assertEqual(resp.status_code, 409)
        self.assertIn('is already taken', resp.get_json()['error'])

    def test_a_channel_in_the_guide_lists_the_check(self):
        from app.routes.channels import _health_checks_for_channel
        acc = seed.make_account()
        on = seed.make_channel(acc, name='In the guide', in_guide=True)
        off = seed.make_channel(acc, name='Elsewhere')
        db.session.commit()
        self.assertEqual(_health_checks_for_channel(on), [self.job])
        self.assertEqual(_health_checks_for_channel(off), [])


class _FailingCursor:
    """A cursor that raises on the first statement starting with `at`, as a kill there would."""

    def __init__(self, cur, at):
        self._cur, self._at = cur, at

    def execute(self, sql, *args):
        if sql.startswith(self._at):
            raise RuntimeError('stopped')
        return self._cur.execute(sql, *args)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(os.path.join(self.tmp.name, 'm.db'))
        self.cur = self.conn.cursor()
        self.cur.executescript("""
            CREATE TABLE channel_groups (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
                is_system BOOLEAN DEFAULT 0 NOT NULL, in_guide BOOLEAN);
            CREATE TABLE channel_group_members (id INTEGER PRIMARY KEY, group_id INTEGER);
            CREATE TABLE channel_group_events (id INTEGER PRIMARY KEY, group_id INTEGER);
            CREATE TABLE on_demand_test_jobs (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
                is_system BOOLEAN NOT NULL DEFAULT 0, status VARCHAR, recur_hour INTEGER, group_id INTEGER);
            INSERT INTO channel_groups VALUES (1, 'My nightly check', 1, 0), (2, 'USA', 0, 1);
            INSERT INTO channel_group_members VALUES (1, 2);
            INSERT INTO channel_group_events VALUES (1, 1), (2, 2);
            INSERT INTO on_demand_test_jobs VALUES (4, 'TV Guide health check', 1, 'SCHEDULED', 3, 1),
                                                   (5, 'USA - health check', 0, 'QUEUED', NULL, 2);
        """)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _dump(self):
        return [self.cur.execute(f'SELECT * FROM {t} ORDER BY id').fetchall()
                for t in ('channel_groups', 'channel_group_members', 'channel_group_events',
                          'on_demand_test_jobs')]

    DONE = [[(2, 'USA', 1)], [(1, 2)], [(2, 2)],
            [(4, 'My nightly check', 1, 'SCHEDULED', 3, None), (5, 'USA - health check', 0, 'QUEUED', None, 2)]]

    def test_the_group_goes_and_the_check_stays(self):
        M._m199_guide_check_owns_itself(self.conn, self.cur)
        self.assertEqual(self._dump(), self.DONE)
        M._m199_guide_check_owns_itself(self.conn, self.cur)
        self.assertEqual(self._dump(), self.DONE)

    def test_stopped_anywhere_it_leaves_everything_and_is_done_from_the_top(self):
        before = self._dump()
        for at in ('UPDATE on_demand_test_jobs', 'DELETE FROM channel_group_members',
                   'DELETE FROM channel_groups', 'ALTER TABLE'):
            with self.subTest(at=at):
                with self.assertRaises(RuntimeError):
                    M._m199_guide_check_owns_itself(self.conn, _FailingCursor(self.cur, at))
                self.conn.rollback()
                self.assertEqual(self._dump(), before)
        M._m199_guide_check_owns_itself(self.conn, self.cur)
        self.assertEqual(self._dump(), self.DONE)

    def test_a_database_with_no_such_group_only_loses_the_column(self):
        self.cur.execute('DELETE FROM channel_groups WHERE id = 1')
        self.conn.commit()
        M._m199_guide_check_owns_itself(self.conn, self.cur)
        self.assertEqual(self._dump()[0], [(2, 'USA', 1)])
        self.assertFalse(M._has_column(self.cur, 'channel_groups', 'is_system'))

    def test_registered_at_its_own_version(self):
        self.assertIs({v: fn for v, _d, fn in M.SCHEMA_MIGRATIONS}[199], M._m199_guide_check_owns_itself)


class NoSecondCheckTests(unittest.TestCase):
    def test_starting_again_makes_no_second_check(self):
        from app import _ensure_system_health_job
        t = make_test_app()
        try:
            _ensure_system_health_job()
            self.assertEqual(OnDemandTestJob.query.filter_by(is_system=True).count(), 1)
        finally:
            t.cleanup()


if __name__ == '__main__':
    unittest.main()
