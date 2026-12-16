"""app/provider_channels.py: one stored row per stream, with an id that never changes
(dev/docs/DESIGN-provider-lineups.md 3.2 and 12, dev/changelog/2029).

What is pinned here:

  - every channel row names a provider channel after any recompute, and rows are one
    provider channel exactly when the fold says they are one stream;
  - the id survives everything the old stream id (the lowest row id of a cluster) did not:
    a deleted row, a host roll, a re-sync;
  - joining a provider folds channels together and leaves `merged_into_id` behind while
    something points at the one absorbed, and leaving splits them again by the rule in the
    design doc, both checked against counts taken from the keys before the change;
  - a channel with no carrier is kept only while something points at it;
  - `stream_key()` is the provider channel id, and an unstamped row's key collides with none.

No network, no real ffmpeg - see CLAUDE.md, Testing.
Run standalone:
  python3 -m unittest tests.test_provider_channels
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import null, select, text  # noqa: E402

from app import db, duplicate_streams, provider_channels  # noqa: E402
from app.account_links import create_provider, set_account_provider  # noqa: E402
from app.database import Account, Channel, ProviderChannel  # noqa: E402
from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.iocount import IOCounter, all_engines  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.a = seed.make_account(name='Alpha')
        self.b = seed.make_account(name='Bravo')
        self.c = seed.make_account(name='Charlie')
        db.session.commit()
        self._pointed = set()
        self._pointer = lambda: select(ProviderChannel.id).where(
            ProviderChannel.id.in_(sorted(self._pointed) or [-1]))

    def tearDown(self):
        if self._pointer in provider_channels._pointers:
            provider_channels._pointers.remove(self._pointer)
        self.t.cleanup()

    def point_at(self, *provider_channel_ids):
        """Stand in for a recording or a group member that stores these ids."""
        self._pointed.update(provider_channel_ids)
        provider_channels.register_pointer(self._pointer)

    def channel(self, account, stream_id, provider_stream_id=None, url=None, **kw):
        # As a sync inserts it: the writer under test is what gives a row its provider channel.
        kw.setdefault('provider_channel', False)
        ch = seed.make_channel(account, stream_id=stream_id, name=f'Ch {stream_id}', **kw)
        ch.provider_stream_id = provider_stream_id
        if url is not None:
            ch.stream_url = url
        elif provider_stream_id is not None:
            ch.stream_url = f'http://{account.name.lower()}.test/u/p/{provider_stream_id}'
        return ch

    def recompute(self):
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()

    def pc_of(self, channel):
        return db.session.execute(
            select(Channel.provider_channel_id).where(Channel.id == channel.id)).scalar()

    def pc(self, pc_id):
        db.session.expire_all()
        return db.session.get(ProviderChannel, pc_id)

    def assert_matches_fold(self):
        """The invariant everything else rests on: no row without a provider channel, and
        two rows share one exactly when the fold put them in one cluster."""
        rows = db.session.execute(select(
            Channel.id, Channel.provider_channel_id, Channel.duplicate_cluster_id)).all()
        self.assertTrue(rows)
        self.assertEqual([r.id for r in rows if r.provider_channel_id is None], [])
        by_pc, by_cluster = {}, {}
        for r in rows:
            by_pc.setdefault(r.provider_channel_id, set()).add(r.id)
            by_cluster.setdefault(r.duplicate_cluster_id or -r.id, set()).add(r.id)
        self.assertEqual(sorted(map(sorted, by_pc.values())),
                         sorted(map(sorted, by_cluster.values())))
        stored = {p.id: p for p in ProviderChannel.query.all()}
        for pc_id, ids in by_pc.items():
            self.assertIn(pc_id, stored)
            self.assertIsNone(stored[pc_id].merged_into_id)
            self.assertIn(stored[pc_id].lead_channel_id, ids)


class AssignTests(_Base):
    def test_every_row_gets_one_and_rows_of_a_url_share_it(self):
        x = self.channel(self.a, 1, url='http://h.test/live/shared')
        y = self.channel(self.b, 1, url='http://h.test/live/shared')
        z = self.channel(self.a, 2, url='http://h.test/live/alone')
        self.recompute()
        self.assert_matches_fold()
        self.assertEqual(self.pc_of(x), self.pc_of(y))
        self.assertNotEqual(self.pc_of(x), self.pc_of(z))
        shared = self.pc(self.pc_of(x))
        self.assertEqual((shared.key_kind, shared.provider_id, shared.stream_key),
                         ('url', None, None))
        self.assertTrue(shared.carried)
        self.assertIsNotNone(shared.first_seen_at)

    def test_accounts_on_a_provider_share_by_stream_id_whatever_the_url(self):
        provider, _ = create_provider('Northwind', [self.a.id, self.b.id])
        x = self.channel(self.a, 1, '4471')
        y = self.channel(self.b, 9, '4471')
        z = self.channel(self.c, 1, '4471')        # on no provider: its URL is its key
        self.recompute()
        self.assert_matches_fold()
        self.assertEqual(self.pc_of(x), self.pc_of(y))
        self.assertNotEqual(self.pc_of(x), self.pc_of(z))
        keyed = self.pc(self.pc_of(x))
        self.assertEqual((keyed.key_kind, keyed.provider_id, keyed.stream_key),
                         ('id', provider.id, '4471'))

    def test_a_url_with_no_scheme_is_a_channel_of_its_own(self):
        create_provider('Northwind', [self.a.id, self.b.id])
        x = self.channel(self.a, 1, '4471', url='broken')
        y = self.channel(self.b, 1, '4471', url='broken')
        self.recompute()
        self.assert_matches_fold()
        self.assertNotEqual(self.pc_of(x), self.pc_of(y))
        self.assertEqual(self.pc(self.pc_of(x)).key_kind, 'url')

    def test_a_second_recompute_changes_nothing(self):
        create_provider('Northwind', [self.a.id, self.b.id])
        self.channel(self.a, 1, '1')
        self.channel(self.b, 1, '1')
        self.channel(self.c, 1, url='http://h.test/live/9')
        self.recompute()
        before = {c.id: c.provider_channel_id for c in Channel.query.all()}
        stats = provider_channels.assign()
        db.session.commit()
        self.assertEqual({k: stats[k] for k in ('created', 'rekeyed', 'merged', 'rows',
                                                'facts', 'removed')},
                         {'created': 0, 'rekeyed': 0, 'merged': 0, 'rows': 0, 'facts': 0,
                          'removed': 0})
        self.assertEqual(before, {c.id: c.provider_channel_id for c in Channel.query.all()})

    def test_a_new_row_that_shares_its_key_with_nobody_still_gets_one(self):
        self.channel(self.a, 1, url='http://h.test/live/1')
        self.recompute()
        late = self.channel(self.a, 2, url='http://h.test/live/2')
        db.session.commit()
        self.assertIsNone(self.pc_of(late))
        self.recompute()
        self.assert_matches_fold()

    def test_the_settled_table_is_checked_without_reading_it_into_python(self):
        """The per-sync cost: with nothing to settle, an id-keyed row is checked in SQL and
        no channel row is hydrated."""
        create_provider('Northwind', [self.a.id, self.b.id])
        for i in range(1, 6):
            self.channel(self.a, i, str(i))
            self.channel(self.b, i, str(i))
        self.recompute()
        with IOCounter(all_engines()) as counter:
            stats = provider_channels.assign(None, [])
        joined = ' | '.join(' '.join(s.split()) for s in counter.statements)
        self.assertEqual((stats['rows'], stats['facts']), (0, 0))
        self.assertNotIn('channels.name', joined)
        self.assertNotIn('INSERT', joined)
        self.assertNotIn('channels.stream_url,', joined)
        # The eighth asks which streams an enabled lineup names that have no channel
        # (_name_lineup_streams(), dev/changelog/2046). Two more keep every row's copy of
        # `carried` in step (_copy_carried_to_rows(), dev/changelog/2047), each starting
        # from the few channels or rows that are not carried.
        self.assertLessEqual(len(counter.statements), 10, joined)

    def test_the_quick_form_and_the_form_that_assumes_nothing_agree(self):
        """recompute() hands assign() the rows whose fold columns moved; settling every row
        from scratch afterwards must find nothing left to do, whatever just changed."""
        provider, _ = create_provider('Northwind', [self.a.id, self.b.id])
        rows = [self.channel(self.a, i, str(i)) for i in range(1, 5)]
        rows += [self.channel(self.b, i, str(i)) for i in range(1, 5)]
        rows += [self.channel(self.c, i, url=f'http://h.test/live/{i % 2}') for i in range(1, 5)]
        self.recompute()

        def _settled():
            stats = provider_channels.assign()
            self.assertEqual((stats['created'], stats['rekeyed'], stats['merged'],
                              stats['rows'], stats['facts'], stats['removed']),
                             (0, 0, 0, 0, 0, 0))
            self.assert_matches_fold()

        _settled()
        # the lowest row of a URL group moves to another group, where it is lowest too
        db.session.get(Channel, rows[8].id).stream_url = 'http://h.test/live/0'
        db.session.commit()
        self.recompute()
        _settled()
        db.session.delete(db.session.get(Channel, rows[0].id))
        db.session.get(Channel, rows[5].id).provider_stream_id = '77'
        db.session.commit()
        self.recompute()
        _settled()
        set_account_provider(self.b.id, None)
        db.session.expire_all()
        _settled()
        set_account_provider(self.c.id, provider.id)
        db.session.expire_all()
        _settled()


class IdSurvivesTests(_Base):
    def test_deleting_the_lowest_row_keeps_the_id(self):
        """The reason the table exists: `duplicate_cluster_id` is the lowest row id of a
        cluster and moves when that row goes."""
        x = self.channel(self.a, 1, url='http://h.test/live/s')
        y = self.channel(self.b, 1, url='http://h.test/live/s')
        z = self.channel(self.c, 1, url='http://h.test/live/s')
        self.recompute()
        pc_id, cluster = self.pc_of(y), db.session.get(Channel, y.id).duplicate_cluster_id
        self.assertEqual(cluster, x.id)
        db.session.delete(db.session.get(Channel, x.id))
        db.session.commit()
        self.recompute()
        self.assertNotEqual(db.session.get(Channel, y.id).duplicate_cluster_id, cluster)
        self.assertEqual(self.pc_of(y), pc_id)
        self.assertEqual(self.pc_of(z), pc_id)
        self.assert_matches_fold()

    def test_a_host_roll_keeps_a_url_keyed_channel(self):
        x = self.channel(self.a, 1, url='http://old.test/live/s')
        y = self.channel(self.b, 1, url='http://old.test/live/s')
        self.recompute()
        pc_id = self.pc_of(x)
        for ch in (x, y):
            db.session.get(Channel, ch.id).stream_url = 'http://new.test/live/s'
        db.session.commit()
        self.recompute()
        self.assertEqual({self.pc_of(x), self.pc_of(y)}, {pc_id})
        self.assertEqual(ProviderChannel.query.count(), 1)

    def test_a_split_leaves_the_id_with_the_lead_carrier(self):
        x = self.channel(self.a, 1, url='http://h.test/live/s', health_score=90)
        y = self.channel(self.b, 1, url='http://h.test/live/s', health_score=10)
        self.recompute()
        pc_id = self.pc_of(x)
        self.assertEqual(self.pc(pc_id).lead_channel_id, x.id)
        db.session.get(Channel, y.id).stream_url = 'http://h.test/live/other'
        db.session.commit()
        self.recompute()
        self.assertEqual(self.pc_of(x), pc_id)
        self.assertNotEqual(self.pc_of(y), pc_id)
        self.assert_matches_fold()

    def test_an_id_keyed_channel_never_takes_another_stream_id(self):
        provider, _ = create_provider('Northwind', [self.a.id])
        x = self.channel(self.a, 1, '5')
        self.recompute()
        old = self.pc_of(x)
        self.point_at(old)
        row = db.session.get(Channel, x.id)
        row.provider_stream_id, row.stream_url = '6', 'http://alpha.test/u/p/6'
        db.session.commit()
        self.recompute()
        self.assertNotEqual(self.pc_of(x), old)
        kept = self.pc(old)
        self.assertEqual((kept.stream_key, kept.carried, kept.lead_channel_id), ('5', False, None))
        self.assertIsNone(kept.merged_into_id)
        # The stream comes back: the same id answers for it.
        again = self.channel(self.a, 2, '5')
        db.session.commit()
        self.recompute()
        self.assertEqual(self.pc_of(again), old)
        self.assertTrue(self.pc(old).carried)

    def test_an_id_is_never_issued_twice(self):
        x = self.channel(self.a, 1, url='http://h.test/live/1')
        self.recompute()
        first = self.pc_of(x)
        db.session.delete(db.session.get(Channel, x.id))
        db.session.commit()
        self.recompute()
        self.assertIsNone(self.pc(first))
        y = self.channel(self.a, 2, url='http://h.test/live/2')
        self.recompute()
        self.assertGreater(self.pc_of(y), first)


class FactsTests(_Base):
    def test_lead_follows_the_kept_copy_through_a_rerank(self):
        x = self.channel(self.a, 1, url='http://h.test/live/s', health_score=90)
        y = self.channel(self.b, 1, url='http://h.test/live/s', health_score=10)
        self.recompute()
        pc_id = self.pc_of(x)
        self.assertEqual(self.pc(pc_id).lead_channel_id, x.id)
        db.session.get(Channel, y.id).health_score = 99      # the after-flush re-rank
        db.session.commit()
        self.assertEqual(self.pc(pc_id).lead_channel_id, y.id)

    def test_carried_is_whether_a_row_is_still_in_its_feed(self):
        x = self.channel(self.a, 1, url='http://h.test/live/s')
        self.recompute()
        pc_id = self.pc_of(x)
        self.assertTrue(self.pc(pc_id).carried)
        long_ago = datetime.utcnow() - timedelta(days=30)
        db.session.get(Channel, x.id).last_seen_at = long_ago
        db.session.get(Account, self.a.id).last_sync_at = datetime.utcnow()
        db.session.commit()
        self.recompute()
        gone = self.pc(pc_id)
        self.assertFalse(gone.carried)
        self.assertIsNotNone(gone.last_carried_at)
        self.assertEqual(self.pc_of(x), pc_id)
        db.session.get(Channel, x.id).last_seen_at = datetime.utcnow()
        db.session.commit()
        self.recompute()
        self.assertTrue(self.pc(pc_id).carried)


class RemovalTests(_Base):
    def test_no_carrier_and_nothing_pointing_is_removed(self):
        x = self.channel(self.a, 1, url='http://h.test/live/1')
        self.recompute()
        pc_id = self.pc_of(x)
        db.session.delete(db.session.get(Channel, x.id))
        db.session.commit()
        self.recompute()
        self.assertIsNone(self.pc(pc_id))

    def test_no_carrier_but_pointed_at_is_kept_as_not_carried(self):
        create_provider('Northwind', [self.a.id])
        x = self.channel(self.a, 1, '5')
        self.recompute()
        pc_id = self.pc_of(x)
        self.point_at(pc_id)
        db.session.delete(db.session.get(Channel, x.id))
        db.session.commit()
        self.recompute()
        kept = self.pc(pc_id)
        self.assertIsNotNone(kept)
        self.assertFalse(kept.carried)
        self.assertIsNone(kept.lead_channel_id)
        self.assertEqual(provider_channels.resolve(pc_id), pc_id)

    def test_a_pointer_that_yields_a_null_does_not_stop_removal(self):
        """`NOT IN` over a set holding a NULL is never true in SQLite, so a pointer over a
        nullable column must not keep every unused channel for good."""
        nulls = lambda: select(null().label('id'))  # noqa: E731
        provider_channels.register_pointer(nulls)
        self.addCleanup(provider_channels._pointers.remove, nulls)
        x = self.channel(self.a, 1, url='http://h.test/live/1')
        self.recompute()
        pc_id = self.pc_of(x)
        db.session.delete(db.session.get(Channel, x.id))
        db.session.commit()
        self.recompute()
        self.assertIsNone(self.pc(pc_id))

    def test_a_kept_channel_gives_up_the_key_of_a_deleted_provider(self):
        """`providers.id` is not AUTOINCREMENT. A channel kept with no carrier that still
        held (provider, stream id) would be handed to the next provider issued that id."""
        from app.account_links import delete_provider
        from app.database import Provider
        provider, _ = create_provider('Northwind', [self.a.id])
        x = self.channel(self.a, 1, '5')
        self.recompute()
        pc_id = self.pc_of(x)
        self.point_at(pc_id)
        db.session.delete(db.session.get(Channel, x.id))
        db.session.commit()
        self.recompute()
        self.assertEqual(self.pc(pc_id).stream_key, '5')
        delete_provider(provider.id)
        db.session.expire_all()
        kept = self.pc(pc_id)
        self.assertEqual((kept.key_kind, kept.provider_id, kept.stream_key), ('url', None, None))
        again = Provider(id=provider.id, name='Harbor')
        db.session.add(again)
        db.session.get(Account, self.b.id).provider_id = provider.id
        other = self.channel(self.b, 1, '5')
        db.session.commit()
        self.recompute()
        self.assertNotEqual(self.pc_of(other), pc_id)

    def test_deleting_an_account_reaches_it(self):
        x = self.channel(self.a, 1, url='http://h.test/live/s')
        y = self.channel(self.b, 1, url='http://h.test/live/s')
        only = self.channel(self.a, 2, url='http://h.test/live/only-a')
        self.recompute()
        shared, lone = self.pc_of(x), self.pc_of(only)
        Channel.query.filter_by(account_id=self.a.id).delete()
        db.session.commit()
        self.recompute()
        self.assertEqual(self.pc_of(y), shared)
        self.assertIsNone(self.pc(lone))
        self.assert_matches_fold()


class JoinAndLeaveTests(_Base):
    def _expected_streams(self, on_provider):
        """How many streams the rows are, counted from the keys alone, with `on_provider`
        (account ids) on one provider and every other account on none."""
        keys = set()
        for ch in Channel.query.all():
            if ch.account_id in on_provider and ch.provider_stream_id is not None:
                keys.add(('id', ch.provider_stream_id))
            else:
                keys.add(('url', ch.stream_url))
        return len(keys)

    def _live(self):
        return ProviderChannel.query.filter(ProviderChannel.merged_into_id.is_(None)).count()

    def _seed_two_accounts(self):
        """Alpha and Bravo list streams 1 to 4 on their own hosts; Bravo also lists 5."""
        rows = {}
        for n in range(1, 5):
            rows[('a', n)] = self.channel(self.a, n, str(n))
            rows[('b', n)] = self.channel(self.b, n, str(n))
        rows[('b', 5)] = self.channel(self.b, 5, '5')
        self.recompute()
        return rows

    def test_the_first_account_to_join_keeps_every_id(self):
        rows = self._seed_two_accounts()
        before = {k: self.pc_of(ch) for k, ch in rows.items()}
        self.assertEqual(self._live(), self._expected_streams(set()))
        provider, _ = create_provider('Northwind', [self.a.id])
        db.session.expire_all()
        self.assertEqual({k: self.pc_of(ch) for k, ch in rows.items()}, before)
        took = self.pc(before[('a', 1)])
        self.assertEqual((took.key_kind, took.provider_id, took.stream_key),
                         ('id', provider.id, '1'))
        self.assertEqual(ProviderChannel.query.count(), 9)
        self.assert_matches_fold()

    def test_a_join_folds_onto_the_channels_already_there(self):
        rows = self._seed_two_accounts()
        provider, _ = create_provider('Northwind', [self.a.id])
        before = {k: self.pc_of(ch) for k, ch in rows.items()}
        absorbed = [before[('b', n)] for n in range(1, 5)]
        self.point_at(*absorbed)
        expected = self._expected_streams({self.a.id, self.b.id})
        self.assertEqual(expected, 5)
        set_account_provider(self.b.id, provider.id)
        db.session.expire_all()
        self.assertEqual(self._live(), expected)
        for n in range(1, 5):
            self.assertEqual(self.pc_of(rows[('b', n)]), before[('a', n)])
            gone = self.pc(before[('b', n)])
            self.assertEqual(gone.merged_into_id, before[('a', n)])
            self.assertEqual((gone.key_kind, gone.stream_key, gone.carried), ('url', None, False))
            self.assertEqual(provider_channels.resolve(gone.id), before[('a', n)])
        # Stream 5 had no channel on the provider, so Bravo's own becomes it and keeps its id.
        self.assertEqual(self.pc_of(rows[('b', 5)]), before[('b', 5)])
        self.assertEqual(self.pc(before[('b', 5)]).stream_key, '5')
        self.assert_matches_fold()

    def test_an_absorbed_channel_nothing_points_at_is_removed(self):
        rows = self._seed_two_accounts()
        provider, _ = create_provider('Northwind', [self.a.id])
        absorbed = self.pc_of(rows[('b', 1)])
        set_account_provider(self.b.id, provider.id)
        self.assertIsNone(self.pc(absorbed))
        self.assertIsNone(provider_channels.resolve(absorbed))
        self.assertEqual(ProviderChannel.query.count(), 5)

    def test_two_accounts_joining_together_become_one_channel_per_stream(self):
        rows = self._seed_two_accounts()
        before = {k: self.pc_of(ch) for k, ch in rows.items()}
        self.point_at(*before.values())
        expected = self._expected_streams({self.a.id, self.b.id})
        create_provider('Northwind', [self.a.id, self.b.id])
        db.session.expire_all()
        self.assertEqual(self._live(), expected)
        for n in range(1, 5):
            kept = self.pc_of(rows[('a', n)])
            self.assertEqual(self.pc_of(rows[('b', n)]), kept)
            other = ({before[('a', n)], before[('b', n)]} - {kept}).pop()
            self.assertEqual(provider_channels.resolve(other), kept)
        self.assert_matches_fold()

    def test_leaving_keeps_the_channel_with_the_carriers_that_stay(self):
        rows = self._seed_two_accounts()
        provider, _ = create_provider('Northwind', [self.a.id, self.b.id])
        db.session.expire_all()
        shared = {n: self.pc_of(rows[('a', n)]) for n in range(1, 5)}
        only_bravo = self.pc_of(rows[('b', 5)])
        self.point_at(*shared.values(), only_bravo)
        expected = self._expected_streams({self.a.id})
        self.assertEqual(expected, 9)
        set_account_provider(self.b.id, None)
        db.session.expire_all()
        self.assertEqual(self._live(), expected)
        for n in range(1, 5):
            # Alpha still carries it: the id, the key and everything pointing at it stay.
            self.assertEqual(self.pc_of(rows[('a', n)]), shared[n])
            self.assertEqual(self.pc(shared[n]).stream_key, str(n))
            self.assertNotEqual(self.pc_of(rows[('b', n)]), shared[n])
        # Nobody else carried stream 5: the channel goes with Bravo and keeps its id.
        self.assertEqual(self.pc_of(rows[('b', 5)]), only_bravo)
        went = self.pc(only_bravo)
        self.assertEqual((went.key_kind, went.provider_id, went.stream_key), ('url', None, None))
        self.assertIsNone(went.merged_into_id)
        self.assert_matches_fold()

    def test_two_url_channels_whose_urls_become_one_are_merged(self):
        x = self.channel(self.a, 1, url='http://h.test/live/one')
        y = self.channel(self.b, 1, url='http://h.test/live/two')
        self.recompute()
        first, second = self.pc_of(x), self.pc_of(y)
        self.point_at(first, second)
        db.session.get(Channel, y.id).stream_url = 'http://h.test/live/one'
        db.session.commit()
        self.recompute()
        kept = self.pc_of(x)
        self.assertEqual(self.pc_of(y), kept)
        self.assertIn(kept, (first, second))
        other = ({first, second} - {kept}).pop()
        self.assertEqual(provider_channels.resolve(other), kept)

    def test_a_merged_channel_gives_up_its_key_so_the_stream_can_come_back(self):
        """An id-keyed channel absorbed after its only carrier left the provider holds no key
        any more: when another account on the provider lists the stream again, the key's new
        channel does not collide with the old row in the unique index."""
        provider, _ = create_provider('Northwind', [self.a.id, self.b.id])
        x = self.channel(self.a, 1, '5', url='http://h.test/live/five')
        c1 = self.channel(self.c, 1, url='http://h.test/live/five')
        c2 = self.channel(self.c, 2, url='http://h.test/live/five')
        self.recompute()
        keyed, by_url = self.pc_of(x), self.pc_of(c1)
        self.assertNotEqual(keyed, by_url)
        self.point_at(keyed)
        set_account_provider(self.a.id, None)
        db.session.expire_all()
        self.assertEqual({self.pc_of(x), self.pc_of(c1), self.pc_of(c2)}, {by_url})
        gone = self.pc(keyed)
        self.assertEqual((gone.merged_into_id, gone.key_kind, gone.stream_key),
                         (by_url, 'url', None))
        back = self.channel(self.b, 1, '5')
        db.session.commit()
        self.recompute()
        fresh = self.pc(self.pc_of(back))
        self.assertNotIn(fresh.id, (keyed, by_url))
        self.assertEqual((fresh.key_kind, fresh.provider_id, fresh.stream_key),
                         ('id', provider.id, '5'))
        self.assertEqual(provider_channels.resolve(keyed), by_url)

    def test_resolve_follows_a_chain_and_survives_a_loop(self):
        ids = []
        for _ in range(3):
            row = ProviderChannel(key_kind='url', first_seen_at=datetime.utcnow())
            db.session.add(row)
            db.session.flush()
            ids.append(row.id)
        db.session.get(ProviderChannel, ids[0]).merged_into_id = ids[1]
        db.session.get(ProviderChannel, ids[1]).merged_into_id = ids[2]
        db.session.commit()
        self.assertEqual(provider_channels.resolve(ids[0]), ids[2])
        self.assertIsNone(provider_channels.resolve(None))
        db.session.get(ProviderChannel, ids[2]).merged_into_id = ids[0]
        db.session.commit()
        self.assertIsNone(provider_channels.resolve(ids[0]))


class StreamKeyTests(_Base):
    def test_stream_key_is_the_provider_channel_id(self):
        x = self.channel(self.a, 1, url='http://h.test/live/s')
        y = self.channel(self.b, 1, url='http://h.test/live/s')
        z = self.channel(self.a, 2, url='http://h.test/live/alone')
        self.recompute()
        keys = duplicate_streams.stream_keys([x.id, y.id, z.id])
        self.assertEqual(keys[x.id], self.pc_of(x))
        self.assertEqual(keys[x.id], keys[y.id])
        self.assertEqual(keys[z.id], self.pc_of(z))
        self.assertEqual(duplicate_streams.row_key(db.session.get(Channel, z.id)), keys[z.id])

    def test_a_missed_lookup_counts_as_its_own_stream(self):
        """A channel missing from a `{channel id: stream key}` map (deleted since, or not
        stamped yet) must not be taken for the provider channel that has its number."""
        from app import test_lookup
        self.assertEqual(test_lookup.stream_total([1, 5], {1: 5}), 2)
        self.assertEqual(test_lookup.stream_total([1, 2], {1: 5, 2: 5}), 1)

    def test_an_unstamped_row_keys_as_itself_and_collides_with_no_id(self):
        x = self.channel(self.a, 1, url='http://h.test/live/1')
        self.recompute()
        late = self.channel(self.a, 2, url='http://h.test/live/2')
        db.session.commit()
        keys = duplicate_streams.stream_keys([x.id, late.id])
        self.assertEqual(keys[late.id], duplicate_streams.own_key(late.id))
        self.assertLess(keys[late.id], 0)
        self.assertEqual(duplicate_streams.row_key(late), keys[late.id])
        self.assertNotIn(keys[late.id], {p.id for p in ProviderChannel.query.all()})


class BackfillTests(_Base):
    def test_a_pending_obligation_is_discharged_once(self):
        from app import migrations
        x = self.channel(self.a, 1, url='http://h.test/live/s')
        y = self.channel(self.b, 1, url='http://h.test/live/s')
        db.session.commit()
        db.session.execute(text(migrations._BACKFILL_LEDGER_DDL))
        db.session.execute(
            text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) '
                 'VALUES (:n, :t)'),
            {'n': migrations._BF_PROVIDER_CHANNELS, 't': '2026-12-14 00:00:00'})
        db.session.commit()
        self.assertTrue(migrations.obligation_pending(migrations._BF_PROVIDER_CHANNELS))
        provider_channels.backfill({})
        self.assertFalse(migrations.obligation_pending(migrations._BF_PROVIDER_CHANNELS))
        self.assertEqual(self.pc_of(x), self.pc_of(y))
        self.assert_matches_fold()

    def test_without_an_obligation_it_does_nothing(self):
        x = self.channel(self.a, 1, url='http://h.test/live/s')
        db.session.commit()
        provider_channels.backfill({})
        self.assertIsNone(self.pc_of(x))

    def test_the_step_registers_before_it_adds_the_column(self):
        """A crash between the two must leave an obligation with no column, never a column
        with no obligation (dev/changelog/686)."""
        import sqlite3
        from app import migrations
        conn = sqlite3.connect(':memory:')
        cur = conn.cursor()
        cur.execute('CREATE TABLE channels (id INTEGER PRIMARY KEY, stream_url TEXT)')
        seen = []
        real = migrations._register_backfill

        def _spy(conn_, cur_, name):
            cols = {r[1] for r in cur_.execute('PRAGMA table_info(channels)').fetchall()}
            seen.append((name, 'provider_channel_id' in cols))
            return real(conn_, cur_, name)

        migrations._register_backfill = _spy
        try:
            migrations._m176_provider_channels(conn, cur)
            migrations._m176_provider_channels(conn, cur)      # re-runnable from the top
        finally:
            migrations._register_backfill = real
        self.assertEqual(seen, [(migrations._BF_PROVIDER_CHANNELS, False)])
        cols = {r[1] for r in cur.execute('PRAGMA table_info(channels)').fetchall()}
        self.assertIn('provider_channel_id', cols)
        sql = cur.execute("SELECT sql FROM sqlite_master WHERE name = 'provider_channels'").fetchone()[0]
        self.assertIn('AUTOINCREMENT', sql)
        self.assertTrue(migrations._backfill_pending(cur, migrations._BF_PROVIDER_CHANNELS))
        conn.close()


if __name__ == '__main__':
    unittest.main()
