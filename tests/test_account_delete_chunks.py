"""An account's delete takes its channels a chunk to a commit, and one a stop interrupts is
finished at the next start.

dev/docs/BUGS.md 2026-12-21 (account delete held the write lock): deleting an account of
20,746 channels was one 288 s transaction, so every recording start or failover in that
window waited on SQLite's one write lock and failed (dev/changelog/2148).

Runs against a throwaway app - never the live dvr.db.
  python3 -m unittest tests.test_account_delete_chunks
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import event  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402

from app import db  # noqa: E402
from app.database import Account, Channel  # noqa: E402
from app.migrations import pending_obligations  # noqa: E402
from app.routes import accounts as routes  # noqa: E402
from tests.support import make_test_app, seed  # noqa: E402


class AccountDeleteChunkTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.account = seed.make_account(name='Going')
        self.other = seed.make_account(name='Staying')
        seed.make_channels(self.account, [f'Gone {i}' for i in range(1, 7)])
        self.kept = seed.make_channel(self.other, name='Stays')
        db.session.commit()
        self.account_id, self.kept_id = self.account.id, self.kept.id

    def tearDown(self):
        self.t.cleanup()

    def _left(self):
        db.session.expire_all()
        return Channel.query.filter_by(account_id=self.account_id).count()

    def _delete(self):
        with mock.patch('app.routes.channels._DELETE_CHUNK_SIZE', 2):
            return routes._delete_account_and_jobs(self.account_id)

    def test_no_write_transaction_deletes_more_than_one_chunk_of_channels(self):
        per_txn, most, deletes = [0], [0], [0]

        def on_execute(conn, cursor, statement, params, context, executemany):
            if statement.lstrip().upper().startswith('DELETE FROM CHANNELS '):
                per_txn[0] += 1
                deletes[0] += 1
                most[0] = max(most[0], per_txn[0])

        def on_commit(conn):
            per_txn[0] = 0

        event.listen(Engine, 'before_cursor_execute', on_execute)
        event.listen(Engine, 'commit', on_commit)
        try:
            deleted, name = self._delete()
        finally:
            event.remove(Engine, 'before_cursor_execute', on_execute)
            event.remove(Engine, 'commit', on_commit)
        self.assertEqual((deleted, name), (True, 'Going'))
        self.assertEqual(self._left(), 0)
        self.assertIsNone(db.session.get(Account, self.account_id))
        self.assertIsNotNone(db.session.get(Channel, self.kept_id))
        self.assertEqual(deletes[0], 3, 'six channels in chunks of two')
        self.assertEqual(most[0], 1, 'a transaction deleted more than one chunk of channels')

    def test_a_finished_delete_owes_nothing(self):
        self._delete()
        self.assertEqual(pending_obligations(routes._DELETE_OBLIGATION), [])

    def test_a_delete_stopped_between_chunks_is_owed_and_finished_at_the_next_start(self):
        from app.routes import channels as channel_routes
        real = channel_routes.delete_channel_chunk
        calls = [0]

        def stop_on_the_second(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError('the process stopped here')
            return real(*args, **kwargs)

        with mock.patch.object(channel_routes, 'delete_channel_chunk', stop_on_the_second):
            with self.assertRaises(RuntimeError):
                self._delete()
        db.session.rollback()
        self.assertEqual(self._left(), 4, 'one chunk went and stayed gone')
        self.assertIsNotNone(db.session.get(Account, self.account_id))
        self.assertEqual(pending_obligations(routes._DELETE_OBLIGATION),
                         [f'account_delete.{self.account_id}'])

        with self.assertLogs(self.t.app.logger, level='WARNING') as logs:
            found = routes.resume_interrupted_deletes(self.t.app)
        self.assertEqual(found, 1)
        self.assertIn('the delete of "Going" was interrupted', '\n'.join(logs.output))
        self.assertIn('4 of its channels are still here', '\n'.join(logs.output))
        self.assertEqual(self._left(), 0)
        self.assertIsNone(db.session.get(Account, self.account_id))
        self.assertEqual(pending_obligations(routes._DELETE_OBLIGATION), [])

    def test_a_recording_that_starts_between_chunks_stops_the_delete_there(self):
        """The commits between chunks are what let one start; the row it is on is never
        taken from under it."""
        from app import long_jobs
        from app.database import Recording
        last = Channel.query.filter_by(account_id=self.account_id).order_by(
            Channel.id.desc()).first().id
        made = []

        def between_chunks(done=None, total=None, text=None):
            if done == 2 and not made:
                made.append(seed.make_recording(status='IN_PROGRESS', channel_id=last,
                                                name='Live').id)
                db.session.commit()

        with mock.patch.object(long_jobs, 'report', side_effect=between_chunks):
            deleted, why = self._delete()
        self.assertFalse(deleted)
        self.assertIn('"Live" is recording from this account right now', why)
        self.assertIn('picks up where it stopped', why)
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(Channel, last))
        self.assertEqual(db.session.get(Recording, made[0]).channel_id, last)
        self.assertEqual(pending_obligations(routes._DELETE_OBLIGATION),
                         [f'account_delete.{self.account_id}'])

    def test_a_resume_that_is_refused_raises_an_alert_and_stays_owed(self):
        from app.database import Alert
        from app.routes import channels as channel_routes
        real = channel_routes.delete_channel_chunk
        calls = [0]

        def stop_on_the_second(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError('the process stopped here')
            return real(*args, **kwargs)

        with mock.patch.object(channel_routes, 'delete_channel_chunk', stop_on_the_second):
            with self.assertRaises(RuntimeError):
                self._delete()
        db.session.rollback()
        row = Channel.query.filter_by(account_id=self.account_id).first().id
        seed.make_recording(status='IN_PROGRESS', channel_id=row, name='Live')
        db.session.commit()
        with self.assertLogs(self.t.app.logger, level='WARNING'):
            routes.resume_interrupted_deletes(self.t.app)
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(Account, self.account_id))
        alert = Alert.query.filter_by(alert_type='ACCOUNT_DELETE_INTERRUPTED').one()
        self.assertIn('"Live" is recording from this account right now', alert.body)
        self.assertEqual(len(pending_obligations(routes._DELETE_OBLIGATION)), 1)

    def test_a_second_delete_is_refused_while_one_runs(self):
        self.assertTrue(routes._delete_lock.acquire(blocking=False))
        try:
            deleted, why = routes._delete_account_and_jobs(self.account_id)
        finally:
            routes._delete_lock.release()
        self.assertFalse(deleted)
        self.assertIn('An account is being deleted right now', why)
        self.assertIsNotNone(db.session.get(Account, self.account_id))

    def test_a_start_with_nothing_owed_finds_nothing(self):
        self.assertEqual(routes.resume_interrupted_deletes(self.t.app), 0)
        self.assertIsNotNone(db.session.get(Account, self.account_id))


if __name__ == '__main__':
    unittest.main()
