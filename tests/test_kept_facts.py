"""An answer about the whole library is kept until a write changes what it reads
(app/kept_facts.py).

dev/docs/BUGS.md 2026-12-18 02:28 PM: Home and the Accounts list counted every account's
channels with guide data on each load, 160 ms over 298,000 channel rows.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from tests.support.app import make_test_app  # noqa: E402
from tests.support.iocount import IOCounter, all_engines  # noqa: E402
from tests.support import seed  # noqa: E402
from app import account_stats, db, kept_facts  # noqa: E402
from app.database import Channel  # noqa: E402


class WritesOfTests(unittest.TestCase):
    """Which answers a statement makes old."""

    def test_a_read_writes_nothing(self):
        for sql in ('SELECT * FROM channels', '  select 1', 'PRAGMA journal_mode=WAL', 'BEGIN',
                    'WITH x AS (SELECT 1) SELECT * FROM x', 'CREATE TABLE t (id)'):
            self.assertEqual(kept_facts._writes_of(sql), [], sql)

    def test_an_insert_and_a_delete_name_the_table(self):
        self.assertEqual(kept_facts._writes_of('INSERT INTO channels (name) VALUES (?)'), ['channels'])
        self.assertEqual(kept_facts._writes_of('INSERT OR REPLACE INTO "epg_entries" VALUES (?)'), ['epg_entries'])
        self.assertEqual(kept_facts._writes_of('REPLACE INTO epg_entries VALUES (?)'), ['epg_entries'])
        self.assertEqual(kept_facts._writes_of('\n DELETE FROM channels WHERE channels.id = ?'), ['channels'])

    def test_an_update_names_the_columns_it_sets(self):
        got = kept_facts._writes_of('UPDATE channels SET health_score=?, name = ? WHERE channels.id = ?')
        self.assertEqual(got[:3], ['channels.*', 'channels.health_score', 'channels.name'])
        self.assertNotIn('channels.epg_channel_id', got)
        # A name too many is fine; the one it sets is never missing.
        got = kept_facts._writes_of(
            'UPDATE channels SET epg_channel_id=(SELECT x FROM t WHERE t.a = channels.id)')
        self.assertIn('channels.epg_channel_id', got)
        self.assertEqual(kept_facts._writes_of('UPDATE OR IGNORE channels SET hidden=1'),
                         ['channels.*', 'channels.hidden'])

    def test_a_column_set_after_a_subquery_is_not_missed(self):
        got = kept_facts._writes_of(
            'UPDATE channels SET health_score=(SELECT s FROM t WHERE t.a = 1), epg_channel_id=? WHERE id=?')
        self.assertIn('channels.epg_channel_id', got)
        self.assertIn('channels.health_score', got)

    def test_an_alias_a_schema_and_a_tuple_assignment_still_name_the_table(self):
        self.assertIn('channels.epg_channel_id',
                      kept_facts._writes_of('UPDATE channels AS c SET epg_channel_id=? WHERE c.id=?'))
        self.assertIn('channels.name', kept_facts._writes_of('UPDATE main.channels SET name=?'))
        self.assertEqual(kept_facts._writes_of('DELETE FROM main.epg_entries'), ['epg_entries'])
        self.assertEqual(kept_facts._writes_of('INSERT INTO main."channels" (name) VALUES (?)'), ['channels'])
        self.assertEqual(
            kept_facts._writes_of('UPDATE channels SET (account_id, epg_channel_id) = (SELECT 1, 2), name=?'),
            ['channels'])

    def test_a_write_that_cannot_be_read_makes_everything_old(self):
        self.assertEqual(kept_facts._writes_of('UPDATE (weird) SET x=1'), ['*'])
        self.assertEqual(kept_facts._writes_of('DELETE channels'), ['*'])

    def test_a_write_after_a_with_clause_is_found(self):
        got = kept_facts._writes_of('WITH gone AS (SELECT id FROM t) DELETE FROM channels WHERE id IN gone')
        self.assertEqual(got, ['channels'])


class KeptTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        acc = seed.make_account()
        self.acc_id = acc.id
        self.ch_id = seed.make_channel(acc, name='One').id
        db.session.commit()
        self.reads = 0

    @property
    def acc(self):
        from app.database import Account
        return db.session.get(Account, self.acc_id)

    def tearDown(self):
        self.t.cleanup()

    def _count(self, reads=('channels.name',), max_age=600):
        def read():
            self.reads += 1
            return {'n': db.session.query(Channel).count(), 'names': sorted(c.name for c in Channel.query)}
        return kept_facts.kept('test', read, reads=reads, max_age=max_age)

    def _fresh(self):
        """What a new request has: a transaction of its own."""
        db.session.rollback()
        db.session.remove()

    def test_a_second_ask_does_not_read_again(self):
        self._fresh()
        first = self._count()
        self._fresh()
        with IOCounter(all_engines()) as c:
            second = self._count()
        self.assertEqual(first, second)
        self.assertEqual(self.reads, 1)
        self.assertEqual(c.queries, 0, c.statements)

    def test_each_caller_gets_its_own_copy(self):
        self._fresh()
        self._count()['names'].append('scribbled')
        self._fresh()
        self.assertNotIn('scribbled', self._count()['names'])

    def test_an_insert_a_delete_and_an_update_of_a_named_column_each_make_it_old(self):
        self._fresh()
        self._count()
        seed.make_channel(self.acc, name='Two')
        db.session.commit()
        self._fresh()
        self.assertEqual(self._count()['n'], 2)
        self.assertEqual(self.reads, 2)

        db.session.get(Channel, self.ch_id).name = 'Renamed'
        db.session.commit()
        self._fresh()
        self.assertIn('Renamed', self._count()['names'])
        self.assertEqual(self.reads, 3)

        db.session.execute(text('DELETE FROM channels WHERE name = :n'), {'n': 'Two'})
        db.session.commit()
        self._fresh()
        self.assertEqual(self._count()['n'], 1)
        self.assertEqual(self.reads, 4)

    def test_an_update_of_another_column_leaves_it_kept(self):
        """A health check writes scores all night; a count that reads none of them stays."""
        self._fresh()
        self._count()
        db.session.get(Channel, self.ch_id).health_score = 12.5
        db.session.commit()
        self._fresh()
        self._count()
        self.assertEqual(self.reads, 1)

    def test_a_whole_table_read_goes_old_on_any_update(self):
        self._fresh()
        self._count(reads=('channels',))
        db.session.get(Channel, self.ch_id).health_score = 12.5
        db.session.commit()
        self._fresh()
        self._count(reads=('channels',))
        self.assertEqual(self.reads, 2)

    def test_a_write_to_another_table_leaves_it_kept(self):
        self._fresh()
        self._count()
        seed.make_account(name='Another')
        db.session.commit()
        self._fresh()
        self._count()
        self.assertEqual(self.reads, 1)

    def test_rows_flushed_and_not_committed_are_read(self):
        """A request that has written reads its own rows, and a rollback takes them back."""
        self._fresh()
        self._count()
        seed.make_channel(self.acc, name='Unsaved')
        self.assertEqual(self._count()['n'], 2)
        db.session.rollback()
        self._fresh()
        self.assertEqual(self._count()['n'], 1)

    def test_a_reader_that_began_before_a_commit_does_not_keep_what_it_read(self):
        """Its transaction cannot see the commit, so its answer is the old one: served to
        itself, never stored for the requests that come after."""
        self._fresh()
        db.session.query(Channel).count()            # this reader's transaction begins here
        with db.engine.connect() as other:
            other.execute(text("UPDATE channels SET name = 'Elsewhere' WHERE id = :i"), {'i': self.ch_id})
            other.commit()
        self._count()
        self._fresh()
        self.assertEqual(self._count()['names'], ['Elsewhere'])
        self.assertEqual(self.reads, 2)

    def test_it_is_read_again_past_its_age(self):
        self._fresh()
        with mock.patch.object(kept_facts.time, 'monotonic', return_value=1000.0):
            self._count(max_age=60)
        self._fresh()
        with mock.patch.object(kept_facts.time, 'monotonic', return_value=1059.0):
            self._count(max_age=60)
        self.assertEqual(self.reads, 1)
        self._fresh()
        with mock.patch.object(kept_facts.time, 'monotonic', return_value=1061.0):
            self._count(max_age=60)
        self.assertEqual(self.reads, 2)

    def test_a_write_nothing_could_read_makes_every_answer_old(self):
        self._fresh()
        self._count()
        kept_facts.changed('*')
        self._fresh()
        self._count()
        self.assertEqual(self.reads, 2)

    def test_two_apps_in_one_process_do_not_read_each_others_answers(self):
        self._fresh()
        self.assertEqual(self._count()['n'], 1)
        other = make_test_app()
        try:
            self.assertEqual(self._count()['n'], 0)
        finally:
            other.cleanup()

    def test_changed_makes_a_table_old_by_hand(self):
        self._fresh()
        self._count()
        kept_facts.changed('channels')
        self._fresh()
        self._count()
        self.assertEqual(self.reads, 2)


class EpgMatchCountsKeptTests(unittest.TestCase):
    """The Accounts list's guide-data counts: kept, and never old."""

    def setUp(self):
        self.t = make_test_app()
        acc = seed.make_account()
        self.acc_id = acc.id
        with_guide = seed.make_channel(acc, name='Guide', epg_channel_id='g.1')
        self.no_match_id = seed.make_channel(acc, name='No match', epg_channel_id='g.2').id
        self.no_id_id = seed.make_channel(acc, name='No id', epg_channel_id='').id
        seed.make_epg_entry(with_guide, offset_minutes=-10)
        db.session.commit()
        db.session.remove()

    def tearDown(self):
        self.t.cleanup()

    def _counts(self):
        db.session.rollback()
        db.session.remove()
        return account_stats.epg_match_counts([self.acc_id])[self.acc_id]

    def test_the_second_load_counts_nothing(self):
        first = self._counts()
        self.assertEqual(first, {'with_epg': 1, 'no_match': 1, 'no_id': 1})
        db.session.rollback()
        db.session.remove()
        with IOCounter(all_engines()) as c:
            again = account_stats.epg_match_counts([self.acc_id])[self.acc_id]
        self.assertEqual(again, first)
        self.assertEqual([s for s in c.statements if 'epg_entries' in s], [])

    def test_a_new_listing_a_new_guide_id_and_a_deleted_row_each_show_at_once(self):
        self._counts()
        seed.make_epg_entry(db.session.get(Channel, self.no_match_id), offset_minutes=-10)
        db.session.commit()
        self.assertEqual(self._counts(), {'with_epg': 2, 'no_match': 0, 'no_id': 1})

        db.session.get(Channel, self.no_id_id).epg_channel_id = 'g.3'
        db.session.commit()
        self.assertEqual(self._counts(), {'with_epg': 2, 'no_match': 1, 'no_id': 0})

        db.session.delete(db.session.get(Channel, self.no_id_id))
        db.session.commit()
        self.assertEqual(self._counts(), {'with_epg': 2, 'no_match': 0, 'no_id': 0})

    def test_a_score_written_by_a_health_check_does_not_recount(self):
        self._counts()
        db.session.get(Channel, self.no_id_id).health_score = 40.0
        db.session.commit()
        db.session.remove()
        with IOCounter(all_engines()) as c:
            account_stats.epg_match_counts([self.acc_id])
        self.assertEqual([s for s in c.statements if 'epg_entries' in s], [])


if __name__ == '__main__':
    unittest.main()
