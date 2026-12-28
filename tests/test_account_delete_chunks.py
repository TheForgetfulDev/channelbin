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

    def _delete_met_by_a_recording(self):
        """The delete, with a recording starting on the account after its first chunk.
        Returns (deleted, why, the recording's id, the row it is on)."""
        from app import long_jobs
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
        db.session.expire_all()
        return deleted, why, made[0], last

    def test_a_recording_that_starts_between_chunks_calls_the_delete_off(self):
        """dev/docs/BUGS.md 2026-12-25 (account delete refused partway): the account was
        left owed and unscheduled, so it never synced and went at the next start. The
        commits between chunks are what let a recording start; the row it is on is never
        taken from under it."""
        from app.database import Alert, Recording
        with self.assertLogs(self.t.app.logger, level='WARNING') as logs:
            deleted, why, rid, last = self._delete_met_by_a_recording()
        self.assertFalse(deleted)
        self.assertIn('"Live" is recording from this account right now', why)
        self.assertIn('This delete was called off: the account is kept', why)
        self.assertIn('was called off', '\n'.join(logs.output))
        self.assertIsNotNone(db.session.get(Channel, last))
        self.assertEqual(db.session.get(Account, self.account_id).channel_count,
                         Channel.query.filter_by(account_id=self.account_id).count())
        self.assertEqual(db.session.get(Recording, rid).channel_id, last)
        self.assertEqual(pending_obligations(routes._DELETE_OBLIGATION), [])
        self.assertEqual(Alert.query.filter_by(alert_type='ACCOUNT_DELETE_INTERRUPTED',
                                               dismissed_at=None).count(), 0)
        db.session.delete(db.session.get(Recording, rid))
        db.session.commit()
        self.assertEqual(routes.resume_interrupted_deletes(self.t.app), 0)
        self.assertIsNotNone(db.session.get(Account, self.account_id),
                             'the next start finished a delete nobody asked for again')

    def test_a_called_off_delete_schedules_the_sync_and_its_sources_again(self):
        from app.database import EpgSource
        source = EpgSource(kind='url', owner_account_id=self.account_id, name='Guide',
                           url='http://guide.test/x.xml', refresh_interval_hours=24)
        db.session.add(source)
        db.session.commit()
        sid = source.id
        with mock.patch('app.scheduler.get_scheduler', return_value=mock.Mock()), \
                mock.patch('app.scheduler.schedule_account_sync') as sync, \
                mock.patch('app.scheduler.schedule_epg_source_refresh') as refresh:
            deleted, *_ = self._delete_met_by_a_recording()
        self.assertFalse(deleted)
        self.assertEqual([c.args[1] for c in sync.call_args_list], [self.account_id])
        self.assertEqual([c.args[1] for c in refresh.call_args_list], [sid])

    def test_a_sync_that_cannot_be_scheduled_again_skips_nothing_after_it(self):
        with mock.patch('app.scheduler.get_scheduler', return_value=mock.Mock()), \
                mock.patch('app.scheduler.schedule_account_sync', side_effect=RuntimeError('locked')), \
                mock.patch.object(routes, 'report_orphaned_guide_groups') as orphans, \
                self.assertLogs(self.t.app.logger, level='ERROR') as logs:
            deleted, *_ = self._delete_met_by_a_recording()
        self.assertFalse(deleted)
        self.assertIn('scheduling its sync again could not be done', '\n'.join(logs.output))
        orphans.assert_called_once()

    def test_a_failed_lineup_clean_up_does_not_skip_the_steps_after_it(self):
        from app import provider_lineups
        from app.database import ProviderLineup
        db.session.add(ProviderLineup(name='List', owner_account_id=self.account_id,
                                      url='http://list.test/x.m3u'))
        db.session.commit()
        with mock.patch.object(provider_lineups, 'forget_jobs', side_effect=RuntimeError('locked')), \
                mock.patch.object(routes, 'report_orphaned_guide_groups') as orphans, \
                self.assertLogs(self.t.app.logger, level='ERROR'):
            self.assertEqual(self._delete(), (True, 'Going'))
        orphans.assert_called_once()

    def test_one_owed_delete_that_fails_at_start_up_does_not_stop_the_next(self):
        from app.migrations import register_obligation
        other = seed.make_account('Other').id
        for account_id in (self.account_id, other):
            register_obligation(f'{routes._DELETE_OBLIGATION}{account_id}')
        db.session.commit()
        with mock.patch.object(routes, '_delete_account_and_jobs',
                               side_effect=[RuntimeError('locked'), (True, 'Other')]) as delete, \
                self.assertLogs(self.t.app.logger, level='ERROR'):
            self.assertEqual(routes.resume_interrupted_deletes(self.t.app), 2)
        self.assertEqual(delete.call_count, 2)

    def test_an_error_partway_says_so_and_stays_owed(self):
        from app.database import Alert
        from app.routes import channels as channel_routes
        with mock.patch.object(channel_routes, 'delete_channel_chunk',
                               side_effect=RuntimeError('disk full')):
            with self.assertRaises(RuntimeError):
                self._delete()
        db.session.expire_all()
        alert = Alert.query.filter_by(alert_type='ACCOUNT_DELETE_INTERRUPTED',
                                      dismissed_at=None).one()
        self.assertIn('"Going"', alert.title)
        self.assertEqual(len(pending_obligations(routes._DELETE_OBLIGATION)), 1)
        self.assertTrue(self._delete()[0])
        db.session.expire_all()
        self.assertEqual(Alert.query.filter_by(alert_type='ACCOUNT_DELETE_INTERRUPTED',
                                               dismissed_at=None).count(), 0)

    def test_a_step_that_fails_after_the_delete_does_not_skip_the_ones_after_it(self):
        with mock.patch.object(routes.channel_hiding, 'refresh_rule_stats_and_commit',
                               side_effect=RuntimeError('locked')), \
                mock.patch.object(routes, 'report_orphaned_guide_groups') as orphans, \
                self.assertLogs(self.t.app.logger, level='ERROR') as logs:
            self.assertEqual(self._delete(), (True, 'Going'))
        self.assertIn('the counts of the hide rules could not be done', '\n'.join(logs.output))
        orphans.assert_called_once()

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

    # dev/docs/BUGS.md 2026-12-28 (work starting under an account delete)

    def _owed(self):
        return pending_obligations(routes._DELETE_OBLIGATION)

    def test_the_delete_is_on_record_before_the_sync_is_stopped(self):
        seen = []

        def stopping(account_id, *a, **k):
            seen.append(self._owed())
            return True

        with mock.patch('app.accounts.stop_sync_and_wait', stopping):
            self.assertTrue(self._delete()[0])
        self.assertEqual(seen, [[f'account_delete.{self.account_id}']])
        self.assertEqual(self._owed(), [])

    def test_an_account_with_no_channels_is_on_record_too(self):
        empty = seed.make_account(name='Empty').id
        db.session.commit()
        seen = []
        with mock.patch('app.accounts.stop_sync_and_wait',
                        side_effect=lambda *a, **k: seen.append(self._owed()) or True):
            self.assertEqual(routes._delete_account_and_jobs(empty), (True, 'Empty'))
        self.assertEqual(seen, [[f'account_delete.{empty}']])
        self.assertEqual(self._owed(), [])

    def test_every_refusal_leaves_nothing_owed(self):
        from datetime import datetime
        from app.database import EpgSource, Recording
        with mock.patch('app.accounts.stop_sync_and_wait', return_value=False):
            self.assertFalse(self._delete()[0])
        self.assertEqual(self._owed(), [], 'a sync that would not stop')
        row = Channel.query.filter_by(account_id=self.account_id).first().id
        rec = seed.make_recording(status='IN_PROGRESS', channel_id=row, name='Live')
        db.session.commit()
        self.assertFalse(self._delete()[0])
        self.assertEqual(self._owed(), [], 'a recording running')
        db.session.delete(db.session.get(Recording, rec.id))
        db.session.add(EpgSource(kind='url', owner_account_id=self.account_id, name='Guide',
                                 url='http://guide.test/x.xml', refresh_started_at=datetime.utcnow()))
        db.session.commit()
        self.assertFalse(self._delete()[0])
        self.assertEqual(self._owed(), [], 'a source refreshing')

    def test_a_refusal_keeps_what_an_earlier_delete_still_owes(self):
        from app.migrations import register_obligation
        register_obligation(f'{routes._DELETE_OBLIGATION}{self.account_id}')
        db.session.commit()
        with mock.patch('app.accounts.stop_sync_and_wait', return_value=False):
            self.assertFalse(self._delete()[0])
        self.assertEqual(self._owed(), [f'account_delete.{self.account_id}'])

    def test_an_error_before_the_first_chunk_stays_owed_and_says_so(self):
        from app.database import Alert
        with mock.patch.object(routes, 'manual_screenshot_paths', side_effect=RuntimeError('disk')):
            with self.assertRaises(RuntimeError):
                self._delete()
        db.session.expire_all()
        self.assertEqual(self._owed(), [f'account_delete.{self.account_id}'])
        self.assertEqual(Alert.query.filter_by(alert_type='ACCOUNT_DELETE_INTERRUPTED',
                                               dismissed_at=None).count(), 1)

    def test_a_sync_is_known_as_running_before_it_asks_about_a_delete(self):
        from app import accounts
        seen = []

        def asked(account_id):
            seen.append(accounts._sync_threads.get(account_id) is not None)
            return True

        with mock.patch.object(accounts, 'account_being_deleted', asked), \
                mock.patch.object(accounts, '_do_sync') as synced:
            accounts.sync_account(self.t.app, self.account_id)
        self.assertEqual(seen, [True])
        self.assertFalse(synced.called)
        self.assertIsNone(accounts._sync_threads.get(self.account_id))

    def test_a_guide_source_is_known_as_refreshing_before_it_asks_about_a_delete(self):
        from app import accounts
        from app.database import EpgSource
        source = EpgSource(kind='url', name='Guide', owner_account_id=self.account_id, url='http://guide.test/x.xml')
        db.session.add(source)
        db.session.commit()
        seen = []

        def asked(account_id):
            seen.append(source.refresh_started_at is not None)
            return True

        with mock.patch.object(accounts, 'account_being_deleted', asked), \
                mock.patch.object(accounts, '_refresh_source') as refreshed:
            count, why = accounts.refresh_source(source, 5, 3, {})
        self.assertEqual((seen, count), ([True], 0))
        self.assertIn('being deleted', why)
        self.assertFalse(refreshed.called)
        self.assertIsNone(source.refresh_started_at)

    def test_a_lineup_is_not_refreshed_under_its_accounts_delete(self):
        from app import provider_lineups
        from app.database import ProviderLineup
        from app.migrations import register_obligation
        lineup = ProviderLineup(name='List', owner_account_id=self.account_id,
                                url='http://list.test/x.m3u')
        db.session.add(lineup)
        db.session.commit()
        lid = lineup.id

        def begins(*a, **k):
            register_obligation(f'{routes._DELETE_OBLIGATION}{self.account_id}')
            db.session.commit()
            return []

        with mock.patch.object(provider_lineups, 'store_lines') as stored:
            with mock.patch.object(provider_lineups, 'fetch_lines', side_effect=begins):
                self.assertIsNone(provider_lineups.refresh(lid))
            self.assertFalse(stored.called, 'a delete that began during the download')
            with mock.patch.object(provider_lineups, 'fetch_lines') as fetched:
                self.assertIsNone(provider_lineups.refresh(lid))
            self.assertFalse(fetched.called)
        started, why = provider_lineups.start_refresh(self.t.app, lid)
        self.assertFalse(started)
        self.assertIn('is being deleted', why)

    def test_a_start_with_nothing_owed_finds_nothing(self):
        self.assertEqual(routes.resume_interrupted_deletes(self.t.app), 0)
        self.assertIsNotNone(db.session.get(Account, self.account_id))


if __name__ == '__main__':
    unittest.main()
