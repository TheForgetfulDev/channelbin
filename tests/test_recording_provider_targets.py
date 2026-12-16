"""A recording and a rule's pick are of a provider channel; `channel_id` is the account's row
it is on (dev/docs/DESIGN-provider-lineups.md 3.2 and 12 stage 3 (c), dev/changelog/2033).

What this file pins:

  - StampTests: writing `channel_id` stamps the row's provider channel, on a recording and
    on a rule's ledger row; a row that loses its channel keeps what it was of.
  - BackfillTests: migration 178's obligation stamps the rows an upgrade finds, leaves a
    row whose channel is gone, and is done once.
  - CarrierTests: the carrier is chosen at the start. A strictly better row on an account
    with a free seat takes the place of the scheduled one and says so; an equal row, or one
    whose account is full, does not.
  - DeleteTests: deleting a row puts a scheduled recording on another account's row of the
    same stream, leaves one that is capturing, and leaves one with no other row.
  - RecoverTests: a start whose row is gone finds a row of its provider channel again, and
    with none says that no subscription lists the channel.
  - PointerTests: a recording still to finish keeps its provider channel; a finished one
    holds none.

No network and no ffmpeg. Throwaway temp SQLite DB.

    python3 -m unittest tests.test_recording_provider_targets
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import account_links as links  # noqa: E402
from app import connection_limits as connlim  # noqa: E402
from app import db, duplicate_streams, migrations, recorder, recording_copies  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import (  # noqa: E402
    Channel, Recording, RecordingEvent, RuleMatch, DIAGNOSTICS, RECORDING_MOVED_TO_COPY,
    REC_STATUS_COMPLETED, REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED,
    detach_channel_references)


class _Case(unittest.TestCase):
    """Three accounts on one provider carry stream 501 (a 70, b 90, c 60); `solo` is another
    stream on the first account alone."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.dvr = os.path.join(self.t._tmpdir, 'dvr')
        os.makedirs(self.dvr, exist_ok=True)
        self.t.sandbox_config({'recording': {
            'dvr_output_dir': self.dvr,
            'capture_log_dir': os.path.join(self.t._tmpdir, 'caplogs'),
            'live_thumbnail': {'enabled': False}}})
        connlim._holders.clear()
        connlim._seat_of.clear()
        self.addCleanup(connlim._seat_of.clear)
        self.addCleanup(connlim._holders.clear)
        self.acct_a = seed.make_account(name='harbor-one', max_connections=1)
        self.acct_b = seed.make_account(name='harbor-two', max_connections=1)
        self.acct_c = seed.make_account(name='harbor-three', max_connections=1)
        self.a = self._row(self.acct_a, 'Harbor News', 'one.example', 70)
        self.b = self._row(self.acct_b, 'Harbor News HD', 'two.example', 90)
        self.c = self._row(self.acct_c, 'Harbor News (C)', 'three.example', 60)
        self.solo = seed.make_channel(self.acct_a, name='Harbor Weather')
        db.session.commit()
        links.create_provider('Harbor', [self.acct_a.id, self.acct_b.id, self.acct_c.id])
        duplicate_streams.recompute_and_commit()
        db.session.expire_all()
        self.stream = self.a.provider_channel_id
        self.assertIsNotNone(self.stream)
        self.assertEqual({self.b.provider_channel_id, self.c.provider_channel_id}, {self.stream})
        self.assertNotEqual(self.solo.provider_channel_id, self.stream)
        self.now = datetime.utcnow().replace(microsecond=0)

    @staticmethod
    def _row(account, name, host, score):
        ch = seed.make_channel(account, name=name)
        ch.stream_url = ch.raw_stream_url = f'http://{host}/live/u{account.id}/p/501.ts'
        ch.provider_stream_id = '501'
        ch.health_score = score
        return ch

    def scheduled(self, channel=None, status=REC_STATUS_SCHEDULED):
        rec = seed.make_recording(
            status=status, name='news', channel_id=(channel or self.a).id,
            start_time=self.now - timedelta(seconds=30), stop_time=self.now + timedelta(hours=1))
        db.session.commit()
        return rec.id

    def start(self, rid):
        with mock.patch('app.scheduler.reschedule_recording_start'), \
                mock.patch.object(recorder, '_launch_segment'):
            recorder.start_recording(self.t.app, rid)
        self.addCleanup(recorder._active.pop, rid, None)
        db.session.expire_all()
        return db.session.get(Recording, rid)

    def events(self, rid, event_type):
        return RecordingEvent.query.filter_by(
            recording_id=rid, event_type=event_type).order_by(RecordingEvent.id).all()

    def level(self):
        self.b.health_score = self.a.health_score
        db.session.commit()


class StampTests(_Case):

    def test_a_new_recording_is_of_its_rows_provider_channel(self):
        rec = db.session.get(Recording, self.scheduled())
        self.assertEqual(rec.provider_channel_id, self.stream)
        self.assertEqual(recording_copies.target_of(rec), self.stream)

    def test_a_move_to_another_channel_changes_what_it_is_of(self):
        rec = db.session.get(Recording, self.scheduled())
        rec.channel_id = self.solo.id
        db.session.commit()
        self.assertEqual(rec.provider_channel_id, self.solo.provider_channel_id)

    def test_a_recording_that_loses_its_row_keeps_what_it_was_of(self):
        rec = db.session.get(Recording, self.scheduled())
        rec.channel_id = None
        db.session.commit()
        self.assertEqual(rec.provider_channel_id, self.stream)

    def test_a_rules_ledger_row_is_stamped_the_same_way(self):
        match = RuleMatch(rule_id=1, channel_id=self.b.id, title_key='harbor tonight',
                          program_start_time=self.now, program_stop_time=self.now,
                          action_taken='scheduled')
        db.session.add(match)
        db.session.commit()
        self.assertEqual(match.provider_channel_id, self.stream)


class BackfillTests(_Case):

    def owe(self):
        with db.engine.begin() as conn:
            conn.exec_driver_sql(migrations._BACKFILL_LEDGER_DDL)
            conn.exec_driver_sql(
                'INSERT OR REPLACE INTO migration_backfills (name, registered_at, completed_at) '
                'VALUES (?, ?, NULL)', (migrations._BF_RECORDING_TARGETS, 'then'))
            conn.exec_driver_sql('UPDATE recordings SET provider_channel_id = NULL')

    def test_it_stamps_what_the_upgrade_found_and_is_done_once(self):
        rid = self.scheduled()
        gone = self.scheduled()
        with db.engine.begin() as conn:
            conn.exec_driver_sql('UPDATE recordings SET channel_id = 999999 WHERE id = ?', (gone,))
        self.owe()
        db.session.expire_all()
        self.assertIsNone(db.session.get(Recording, rid).provider_channel_id)
        recording_copies.backfill_targets(load_config())
        db.session.expire_all()
        self.assertEqual(db.session.get(Recording, rid).provider_channel_id, self.stream)
        self.assertIsNone(db.session.get(Recording, gone).provider_channel_id,
                          'a row whose channel is gone names nothing')
        self.assertFalse(migrations.obligation_pending(migrations._BF_RECORDING_TARGETS))

    def test_nothing_owed_nothing_done(self):
        rid = self.scheduled()
        with db.engine.begin() as conn:
            conn.exec_driver_sql('UPDATE recordings SET provider_channel_id = NULL')
        recording_copies.backfill_targets(load_config())
        db.session.expire_all()
        self.assertIsNone(db.session.get(Recording, rid).provider_channel_id)


class CarrierTests(_Case):

    def test_a_better_row_with_a_free_seat_is_the_better_carrier(self):
        self.assertEqual(recording_copies.better_carrier(self.a, 1, load_config()).id, self.b.id)
        target = recording_copies.start_target(self.a, 1, load_config())
        self.assertEqual((target.channel.id, target.own, target.better), (self.b.id, False, True))

    def test_an_equal_row_never_takes_the_place(self):
        self.level()
        self.assertIsNone(recording_copies.better_carrier(self.a, 1, load_config()))

    def test_a_better_row_on_a_full_account_does_not(self):
        self.assertTrue(connlim.try_acquire(self.acct_b.id, 'recording', 999999))
        self.assertIsNone(recording_copies.better_carrier(self.a, 1, load_config()))

    def test_the_start_takes_the_better_row_and_says_why(self):
        rid = self.scheduled()
        rec = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertEqual(rec.provider_channel_id, self.stream)
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS)
        self.assertIn('two.example', rec.url)
        self.assertEqual({acct for acct, holders in connlim._holders.items()
                          if ('recording', rid) in holders}, {self.acct_b.id})
        [ev] = self.events(rid, RECORDING_MOVED_TO_COPY)
        self.assertIn('its health score there is higher', ev.detail)
        self.assertEqual(json.loads(ev.extra_data)['reason'], 'better_carrier')

    def test_the_start_stays_when_no_row_is_better(self):
        self.level()
        rid = self.scheduled()
        rec = self.start(rid)
        self.assertEqual(rec.channel_id, self.a.id)
        self.assertEqual(self.events(rid, RECORDING_MOVED_TO_COPY), [])


class DeleteTests(_Case):

    def test_a_scheduled_recording_goes_to_the_best_row_left(self):
        rid = self.scheduled()
        detach_channel_references([self.a.id])
        db.session.commit()
        rec = db.session.get(Recording, rid)
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertEqual(rec.provider_channel_id, self.stream)
        self.assertIn('two.example', rec.url)
        [ev] = self.events(rid, RECORDING_MOVED_TO_COPY)
        self.assertIn('was deleted', ev.detail)
        self.assertEqual(json.loads(ev.extra_data)['reason'], 'row_deleted')

    def test_its_rule_ledger_row_moves_with_it(self):
        rid = self.scheduled()
        match = RuleMatch(rule_id=1, channel_id=self.a.id, recording_id=rid,
                          title_key='harbor tonight', program_start_time=self.now,
                          program_stop_time=self.now, action_taken='scheduled')
        db.session.add(match)
        db.session.commit()
        detach_channel_references([self.a.id])
        db.session.commit()
        db.session.expire_all()
        self.assertEqual((match.channel_id, match.provider_channel_id),
                         (self.b.id, self.stream))

    def test_a_row_being_deleted_with_it_is_never_where_it_goes(self):
        rid = self.scheduled()
        detach_channel_references([self.a.id, self.b.id])
        db.session.commit()
        self.assertEqual(db.session.get(Recording, rid).channel_id, self.c.id)

    def test_a_capturing_recording_is_left_on_its_row(self):
        rid = self.scheduled(status=REC_STATUS_IN_PROGRESS)
        detach_channel_references([self.a.id])
        db.session.commit()
        self.assertEqual(db.session.get(Recording, rid).channel_id, self.a.id)

    def test_with_no_other_row_it_is_left_as_it_was(self):
        rid = self.scheduled(self.solo)
        detach_channel_references([self.solo.id])
        db.session.commit()
        rec = db.session.get(Recording, rid)
        self.assertEqual(rec.channel_id, self.solo.id)
        self.assertEqual(rec.provider_channel_id, self.solo.provider_channel_id)


class RecoverTests(_Case):

    def orphan(self, stream):
        rid = self.scheduled()
        with db.engine.begin() as conn:
            conn.exec_driver_sql(
                'UPDATE recordings SET channel_id = 999999, provider_channel_id = ? '
                'WHERE id = ?', (stream, rid))
        db.session.expire_all()
        return rid

    def test_a_start_whose_row_is_gone_finds_a_row_of_its_channel(self):
        rid = self.orphan(self.stream)
        recorder._recover_carrier(rid)
        db.session.expire_all()
        rec = db.session.get(Recording, rid)
        self.assertEqual(rec.channel_id, self.b.id, 'the best-scored row')
        self.assertIn('two.example', rec.url)
        [ev] = self.events(rid, RECORDING_MOVED_TO_COPY)
        self.assertIn('was deleted', ev.detail)

    def test_the_start_itself_asks(self):
        rid = self.orphan(self.stream)
        rec = self.start(rid)
        self.assertEqual(rec.channel_id, self.b.id)
        self.assertEqual(rec.status, REC_STATUS_IN_PROGRESS)

    def test_with_no_row_left_it_says_no_subscription_lists_the_channel(self):
        rid = self.orphan(self.solo.provider_channel_id)
        Channel.query.filter_by(id=self.solo.id).delete()
        db.session.commit()
        recorder._recover_carrier(rid)
        recorder._recover_carrier(rid)
        db.session.expire_all()
        self.assertEqual(db.session.get(Recording, rid).channel_id, 999999)
        [note] = [e for e in self.events(rid, DIAGNOSTICS)
                  if json.loads(e.extra_data or '{}').get('kind') == 'no_carrier']
        self.assertIn('None of your accounts lists this channel right now', note.detail)


class PointerTests(_Case):

    def pointed(self):
        return {r[0] for r in db.session.execute(recording_copies._pointed_provider_channels())}

    def test_a_recording_still_to_finish_keeps_its_provider_channel(self):
        self.scheduled()
        self.assertEqual(self.pointed(), {self.stream})

    def test_a_finished_recording_holds_none(self):
        self.scheduled(status=REC_STATUS_COMPLETED)
        self.assertEqual(self.pointed(), set())

    def test_it_is_registered_with_the_provider_channels(self):
        from app import provider_channels
        self.assertIn(recording_copies._pointed_provider_channels, provider_channels._pointers)


if __name__ == '__main__':
    unittest.main()
