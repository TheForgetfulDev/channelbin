"""The guide belongs to the provider channel (dev/changelog/2039,
DESIGN-provider-lineups.md 8): one resolved guide per stream, stored once, whichever
account's row plays it.

  - OrderAndKeyTests: unit_order() merges the carriers' orders by rank and unit_key() picks
    a person's answer, else the first carrier id the source lists - pure.
  - OneGuideTests: two accounts' rows of one stream read one guide; an import writes one row
    per provider channel, under the one carrier id the file lists; with one carrier the
    answers are the ones a channel row had.
  - TeardownTests: hiding one row keeps the guide and hiding the last takes it; deleting a
    row that is not the stream's last keeps it and the last row takes it; a merge folds the
    merged channel's answers and listings into the survivor.
  - BackfillTests: migration 180's backfill over tables in the shape before it - copies of
    one stream fold into one guide, answers follow the lead row, and a second run starts
    again from the kept tables.

Runs against a throwaway app - never the live dvr.db.
  python3 -m unittest tests.test_provider_channel_guide
"""
import os
import sys
import unittest
from unittest import mock
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from app import db, duplicate_streams, migrations  # noqa: E402
from app import epg_sources as es  # noqa: E402
from app.accounts import import_source  # noqa: E402
from app.channel_hiding import purge_hidden_epg  # noqa: E402
from app.database import (Channel, ChannelGroup, EPGEntry, EpgAlternateEntry,  # noqa: E402
                          EpgChannelKey, EpgChannelStretch, EpgSource,
                          EpgSourceSubscription, ProviderChannel, EPG_KEY_ACCEPTED,
                          EPG_KEY_ORIGIN_MANUAL)
from app.epg_sources import Carrier, IgnoredId, Unit, unit_key, unit_order  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.guide import first_source, override, pc  # noqa: E402
from tests.support.seed import make_epg_source  # noqa: E402
from tests.test_epg_sources import BANNER, CFG, REAL, _schedule, _xmltv  # noqa: E402


def _unit(*carriers, pc_id=9, first=None, override_id=None):
    rows = tuple(Carrier(aid, eid, 100 + i) for i, (aid, eid) in enumerate(carriers))
    return Unit(pc_id, not rows, first, override_id, 'Chan', rows, 100 if rows else None)


class OrderAndKeyTests(unittest.TestCase):

    def test_one_carriers_order_is_its_accounts(self):
        self.assertEqual(unit_order(_unit((1, 'a')), {1: [5, 6, 7]}), [5, 6, 7])

    def test_carriers_orders_merge_by_rank_in_account_order(self):
        """Every carrier's first source, then every carrier's second: for accounts following
        one provider's list (8, then each one's own guide) that is the list with the own
        guides in the slot in turn."""
        u = _unit((2, 'x'), (3, 'y'), (5, 'z'))
        self.assertEqual(unit_order(u, {2: [8, 20], 3: [8, 30], 5: [8, 50, 60]}),
                         [8, 20, 30, 50, 60])
        self.assertEqual(unit_order(u, {2: [20], 3: [8, 30], 5: []}), [20, 8, 30])

    def test_a_channel_nobody_carries_visibly_has_no_order(self):
        self.assertEqual(unit_order(_unit(), {1: [5]}), [])

    def test_a_persons_key_wins(self):
        u = _unit((1, 'a.id'), (2, 'b.id'))
        self.assertEqual(unit_key(u, 8, {1: [8], 2: [8]}, {(9, 8): 'mine'}, {'b.id'}, False),
                         'mine')

    def test_else_the_first_carrier_id_the_source_lists(self):
        u = _unit((1, 'a.id'), (2, 'B.id'))
        subs = {1: [8], 2: [8]}
        self.assertEqual(unit_key(u, 8, subs, {}, {'b.id'}, False), 'B.id')
        self.assertEqual(unit_key(u, 8, subs, {}, {'a.id', 'b.id'}, False), 'a.id')
        self.assertEqual(unit_key(u, 8, subs, {}, None, False), 'a.id',
                         'no directory to ask: the first carrier that reads the source')

    def test_an_id_is_tried_first_in_the_guide_it_was_written_for(self):
        """A subscription's own id found in a curator's file is often a neighbor's (the base
        channel's id on its +1), so the list's id goes first in the list's guide, and each
        subscription's id first in its own. Measured on a copy of prod: 2,790 showings on
        106 channels kept the wrong schedule without this (dev/changelog/2039)."""
        rows = (Carrier(2, 'base.uk', 100, own_source_id=20),      # a subscription, own guide 20
                Carrier(4, 'base.uk.plus1', 101))                  # a curated list, guide 8 first
        u = Unit(9, False, None, None, 'Chan', rows, 100)
        subs = {2: [8, 20], 4: [8, 30]}
        listed = {'base.uk', 'base.uk.plus1'}
        self.assertEqual(unit_key(u, 8, subs, {}, listed, False), 'base.uk.plus1')
        self.assertEqual(unit_key(u, 8, subs, {}, {'base.uk'}, False), 'base.uk',
                         'the list\'s id is not in the file: the next carrier\'s is read')
        self.assertEqual(unit_key(u, 20, subs, {}, listed, False), 'base.uk')
        self.assertEqual(unit_key(u, 8, subs, {(9, 8): 'mine'}, listed, False), 'mine')

    def test_a_real_schedule_and_a_much_longer_one_are_read_before_the_first_id(self):
        """A curator's placeholder id (one program all day) never hides the real schedule the
        same file holds under another of the channel's ids, and an id reaching days further
        is read; an id with about as many listings (a neighbor's) never displaces the first
        (dev/changelog/2039)."""
        cov = es.Coverage
        pick = es.pick_listed_id
        ids = ['first', 'second']
        self.assertEqual(pick(ids, {'first': cov(32, 1), 'second': cov(190, 40)}.get), 'second')
        self.assertEqual(pick(ids, {'first': cov(137, 30), 'second': cov(280, 60)}.get), 'second')
        self.assertEqual(pick(ids, {'first': cov(149, 30), 'second': cov(151, 30)}.get), 'first')
        self.assertEqual(pick(ids, {'first': cov(100, 30), 'second': cov(149, 30)}.get), 'first')
        self.assertEqual(pick(ids, {'second': cov(5, 1)}.get), 'second')
        self.assertEqual(pick(ids, {'first': cov(5, 1), 'second': cov(9, 1)}.get), 'second',
                         'neither is a real schedule: the longer still wins by the same margin')
        self.assertIsNone(pick(ids, {}.get))
        self.assertEqual(pick(ids, {'first': True, 'second': True}.get), 'first',
                         'only "listed" is known: the first in order')

    def test_only_carriers_whose_account_reads_the_source_bring_an_id(self):
        u = _unit((1, 'a.id'), (2, 'b.id'))
        self.assertEqual(unit_key(u, 8, {1: [7], 2: [8]}, {}, None, False), 'b.id')
        self.assertEqual(unit_key(u, 9, {1: [7], 2: [8]}, {}, None, False), 'a.id',
                         'a source nobody reads any more still names its rows')

    def test_an_ignored_id_takes_that_carriers_id_out(self):
        u = _unit((1, 'a.id'), (2, 'b.id'))
        subs = {1: [8], 2: [8]}
        self.assertEqual(unit_key(u, 8, subs, {(9, 8): IgnoredId('A.ID')}, None, False), 'b.id')
        self.assertIsNone(unit_key(_unit((1, 'a.id')), 8, subs, {(9, 8): IgnoredId('a.id')},
                                   None, False))

    def test_with_one_carrier_it_is_channel_key(self):
        for eid, answer in (('a.id', None), ('a.id', 'mine'), (None, 'mine'), (None, None),
                            ('a.id', IgnoredId('a.id')), ('a.id', IgnoredId('old.id'))):
            u = _unit((1, eid))
            self.assertEqual(unit_key(u, 8, {1: [8]}, {(9, 8): answer} if answer else {},
                                      None, False),
                             es.channel_key(eid, answer), (eid, answer))


class _TwoAccounts(unittest.TestCase):
    """Alpha and Beta each carry one stream (`a_row`, `b_row`, one provider channel), and
    each owns a guide: Alpha's lists `a.id`, Beta's lists `b.id`."""

    def setUp(self):
        self.t = make_test_app()
        self.alpha = seed.make_account(name='Alpha')
        self.beta = seed.make_account(name='Beta')
        self.a_src = make_epg_source(self.alpha)
        self.b_src = make_epg_source(self.beta)
        self.a_row = seed.make_channel(self.alpha, name='News (Alpha)', epg_channel_id='a.id')
        self.b_row = seed.make_channel(self.beta, name='News (Beta)', epg_channel_id='b.id')
        self.pc = seed.one_stream(self.a_row, self.b_row)
        db.session.get(ProviderChannel, self.pc).lead_channel_id = self.a_row.id
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _import(self, source, listings):
        n, reason = import_source(db.session.get(EpgSource, source.id), _xmltv(listings),
                                  epg_days=3, cfg=CFG)
        db.session.expire_all()
        return n, reason

    def _guide(self):
        return [(e.source_id, e.title) for e in EPGEntry.query.filter_by(
            provider_channel_id=self.pc).order_by(EPGEntry.start_time)]


class OneGuideTests(_TwoAccounts):

    def test_both_rows_read_the_one_guide(self):
        n, reason = self._import(self.a_src, _schedule('a.id', REAL))
        self.assertIsNone(reason)
        self.assertEqual(n, 3)
        self.assertEqual(EPGEntry.query.count(), 3, 'one row per provider channel, not per account')
        self.assertEqual({first_source(self.a_row), first_source(self.b_row)}, {self.a_src.id})
        self.assertEqual(es.channel_guide_view(self.b_row, False)['active'].id, self.a_src.id,
                         "Beta's row shows the stream's guide, though Beta does not read it")

    def test_the_first_carriers_real_schedule_starts_the_guide_and_the_other_is_kept(self):
        self._import(self.b_src, _schedule('b.id', ['B News', 'B Film', 'B Sport']))
        self.assertEqual(first_source(self.a_row), self.b_src.id, 'the only source with listings')
        self._import(self.a_src, _schedule('a.id', REAL))
        self.assertEqual(first_source(self.a_row), self.a_src.id,
                         'carriers in account order: Alpha\'s first choice comes first')
        self.assertEqual({s for s, _t in self._guide()}, {self.a_src.id})
        self.assertEqual(EpgAlternateEntry.query.filter_by(provider_channel_id=self.pc).count(), 3)

    def test_a_banner_from_the_first_carrier_loses_to_the_others_real_schedule(self):
        self._import(self.a_src, _schedule('a.id', BANNER))
        self._import(self.b_src, _schedule('b.id', REAL))
        self.assertEqual(first_source(self.b_row), self.b_src.id)

    def test_a_source_both_read_is_imported_under_the_one_id_it_lists(self):
        """Both accounts read Alpha's source; only Beta's id is in its file. The channel is
        keyed on that id, once."""
        db.session.add(EpgSourceSubscription(source_id=self.a_src.id, account_id=self.beta.id,
                                             priority=2))
        db.session.commit()
        n, _reason = self._import(self.a_src, _schedule('b.id', REAL))
        self.assertEqual(n, 3)
        self.assertEqual([t for _s, t in self._guide()], REAL)
        self.assertEqual(es.channel_guide_view(self.a_row, False)['key'], 'b.id')

    def test_a_file_listing_both_ids_gives_the_channel_one_schedule(self):
        db.session.add(EpgSourceSubscription(source_id=self.a_src.id, account_id=self.beta.id,
                                             priority=2))
        db.session.commit()
        n, _reason = self._import(self.a_src, _schedule('a.id', REAL)
                                  + _schedule('b.id', ['X', 'Y', 'Z']))
        self.assertEqual(n, 3, 'the first carrier id the file lists, not both')
        self.assertEqual([t for _s, t in self._guide()], REAL)

    def test_a_key_set_from_one_row_is_the_channels(self):
        self._import(self.a_src, _schedule('other.id', REAL))
        change = es.set_channel_key(self.b_row, db.session.get(EpgSource, self.a_src.id),
                                    'other.id', case_sensitive=False)
        db.session.commit()
        self.assertIsNotNone(change)
        row = EpgChannelKey.query.one()
        self.assertEqual((row.provider_channel_id, row.key), (self.pc, 'other.id'))
        self._import(self.a_src, _schedule('other.id', REAL))
        self.assertEqual([t for _s, t in self._guide()], REAL)

    def test_an_override_set_from_one_row_is_the_channels(self):
        self._import(self.a_src, _schedule('a.id', REAL))
        self._import(self.b_src, _schedule('b.id', ['B News', 'B Film', 'B Sport']))
        es.set_source_override(self.a_row, db.session.get(EpgSource, self.b_src.id),
                               case_sensitive=False)
        db.session.commit()
        self.assertEqual(override(self.b_row), self.b_src.id)
        self.assertEqual(first_source(self.b_row), self.b_src.id)
        self.assertEqual({s for s, _t in self._guide()}, {self.b_src.id})

    def test_an_accounts_numbers_count_the_channels_it_carries(self):
        self._import(self.a_src, _schedule('a.id', REAL))
        counts = es.active_counts_by_accounts([self.alpha.id, self.beta.id])
        self.assertEqual(counts, {self.alpha.id: {self.a_src.id: 1},
                                  self.beta.id: {self.a_src.id: 1}})
        from app.accounts import account_listing_count
        self.assertEqual((account_listing_count(self.alpha.id),
                          account_listing_count(self.beta.id)), (3, 3))


class TeardownTests(_TwoAccounts):

    def setUp(self):
        super().setUp()
        self._import(self.a_src, _schedule('a.id', REAL))

    def test_hiding_one_row_keeps_the_guide(self):
        db.session.get(Channel, self.b_row.id).hidden = True
        db.session.commit()
        self.assertEqual(purge_hidden_epg(), 0)
        db.session.commit()
        self.assertEqual(len(self._guide()), 3)
        self.assertEqual(first_source(self.a_row), self.a_src.id)

    def test_hiding_the_last_visible_row_takes_it_and_keeps_a_persons_key(self):
        db.session.add(EpgChannelKey(provider_channel_id=self.pc, source_id=self.b_src.id,
                                     key='mine', origin=EPG_KEY_ORIGIN_MANUAL,
                                     status=EPG_KEY_ACCEPTED))
        for row in (self.a_row, self.b_row):
            db.session.get(Channel, row.id).hidden = True
        db.session.commit()
        self.assertEqual(purge_hidden_epg(), 3)
        db.session.commit()
        self.assertEqual(self._guide(), [])
        self.assertIsNone(first_source(self.a_row))
        self.assertEqual(EpgChannelKey.query.count(), 1)

    def test_a_hidden_carrier_brings_no_source_and_no_id(self):
        db.session.get(Channel, self.a_row.id).hidden = True
        db.session.commit()
        unit = es.load_unit(self.pc)
        self.assertEqual([c.account_id for c in unit.carriers], [self.beta.id])
        self.assertFalse(unit.hidden)

    def test_deleting_one_row_keeps_the_guide(self):
        db.session.delete(db.session.get(Channel, self.b_row.id))
        db.session.flush()
        duplicate_streams.recompute()
        db.session.commit()
        self.assertEqual(len(self._guide()), 3)

    def test_the_last_row_takes_everything(self):
        db.session.add(EpgChannelKey(provider_channel_id=self.pc, source_id=self.b_src.id,
                                     key='mine', origin=EPG_KEY_ORIGIN_MANUAL,
                                     status=EPG_KEY_ACCEPTED))
        for row in (self.a_row, self.b_row):
            db.session.delete(db.session.get(Channel, row.id))
        db.session.flush()
        duplicate_streams.recompute()
        db.session.commit()
        self.assertEqual((EPGEntry.query.count(), EpgAlternateEntry.query.count(),
                          EpgChannelKey.query.count(), EpgChannelStretch.query.count()),
                         (0, 0, 0, 0))

    def test_forget_takes_only_the_channels_named(self):
        other = seed.make_channel(self.alpha, name='Film', epg_channel_id='film.id')
        db.session.commit()
        self._import(self.a_src, _schedule('a.id', REAL) + _schedule('film.id', REAL))
        self.assertEqual(es.forget_provider_channels([self.pc]), 3)
        db.session.commit()
        self.assertEqual(EPGEntry.query.filter_by(provider_channel_id=pc(other)).count(), 3)
        self.assertIsNone(first_source(self.a_row))

    def test_a_merge_folds_the_merged_channels_guide_into_the_survivor(self):
        """The merged channel had a guide and a key; the survivor had neither."""
        fresh = seed.make_channel(self.beta, name='News again', epg_channel_id='zz.id')
        db.session.add(EpgChannelKey(provider_channel_id=self.pc, source_id=self.b_src.id,
                                     key='mine', origin=EPG_KEY_ORIGIN_MANUAL,
                                     status=EPG_KEY_ACCEPTED))
        db.session.commit()
        new = pc(fresh)
        es.provider_channels_changed({self.pc: new}, [])
        db.session.commit()
        self.assertEqual(EPGEntry.query.filter_by(provider_channel_id=new).count(), 3)
        self.assertEqual(EPGEntry.query.filter_by(provider_channel_id=self.pc).count(), 0)
        self.assertEqual(first_source(fresh), self.a_src.id)
        self.assertEqual(EpgChannelKey.query.one().provider_channel_id, new)
        self.assertEqual(self._owed(), [new])

    def _owed(self):
        db.session.expire_all()
        return [p.id for p in ProviderChannel.query.filter_by(guide_resolve_owed=True)]

    def test_the_owed_re_resolve_is_cleared_only_once_it_has_run(self):
        """A re-resolve that fails leaves the channel owing it, and the next call does it
        (dev/changelog/2039): the obligation is a column, not something a process holds."""
        fresh = seed.make_channel(self.beta, name='News again', epg_channel_id='zz.id')
        db.session.commit()
        new = pc(fresh)
        es.provider_channels_changed({self.pc: new}, [])
        db.session.commit()
        with mock.patch.object(es, 'reresolve_channels', side_effect=RuntimeError('locked')):
            with self.assertRaises(RuntimeError):
                es.settle_owed_guides(False)
        self.assertEqual(self._owed(), [new])
        with self.assertLogs('app.epg_sources', level='WARNING') as logs:
            self.assertEqual(es.settle_owed_guides(False, resumed=True), 1)
        self.assertIn('1 provider channel(s) were still owed', logs.output[0])
        self.assertEqual(self._owed(), [])
        self.assertEqual(es.settle_owed_guides(False), 0)

    def test_a_channel_asked_for_again_while_it_is_resolved_stays_owed(self):
        """dev/docs/BUGS.md 2026-12-25 (guide choice asked for again): the clear took the
        mark a second change set after the channel had been resolved."""
        other = seed.make_channel(self.beta, name='Film', epg_channel_id='film.id')
        db.session.commit()
        asked, once = self.pc, pc(other)
        es.owe_guide_resolve([asked, once])
        db.session.commit()
        real = es.reresolve_channels

        def asked_again(ids, *args, **kw):
            out = real(ids, *args, **kw)
            es.owe_guide_resolve([asked])
            db.session.commit()
            return out

        with mock.patch.object(es, 'reresolve_channels', asked_again):
            self.assertEqual(es.settle_owed_guides(False), 2)
        self.assertEqual(self._owed(), [asked])
        es.settle_owed_guides(False)
        self.assertEqual(self._owed(), [])

    def test_a_merge_never_puts_a_second_guide_beside_the_survivors(self):
        fresh = seed.make_channel(self.beta, stream_id=50, name='News again',
                                  epg_channel_id='b2.id')
        db.session.commit()
        self._import(self.b_src, _schedule('b2.id', ['B News', 'B Film', 'B Sport']))
        new = pc(fresh)
        self.assertEqual(first_source(fresh), self.b_src.id)
        es.provider_channels_changed({self.pc: new}, [])
        db.session.commit()
        self.assertEqual({e.source_id for e in EPGEntry.query.filter_by(provider_channel_id=new)},
                         {self.b_src.id})
        self.assertEqual({e.source_id for e in
                          EpgAlternateEntry.query.filter_by(provider_channel_id=new)},
                         {self.a_src.id})

    def test_the_upgrade_adds_the_count_and_clears_a_gone_lineups_activity_twice_over(self):
        import sqlite3
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE provider_channels (id INTEGER PRIMARY KEY);
            INSERT INTO provider_channels VALUES (1);
            CREATE TABLE provider_lineups (id INTEGER PRIMARY KEY);
            INSERT INTO provider_lineups VALUES (5);
            CREATE TABLE provider_lineup_events (id INTEGER PRIMARY KEY, lineup_id INTEGER);
            INSERT INTO provider_lineup_events VALUES (1, 4), (2, 5), (3, NULL);""")
        for _ in range(2):
            migrations._m209_guide_resolve_asks(conn, conn.cursor())
        self.assertEqual(conn.execute('SELECT guide_resolve_asks FROM provider_channels').fetchall(), [(0,)])
        self.assertEqual(conn.execute('SELECT id FROM provider_lineup_events ORDER BY id').fetchall(),
                         [(2,), (3,)])

    def test_the_hook_does_nothing_while_the_upgrade_has_not_folded_the_guide(self):
        db.session.execute(text(migrations._BACKFILL_LEDGER_DDL))
        db.session.execute(
            text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) VALUES (:n, :t)'),
            {'n': migrations._BF_PROVIDER_GUIDES, 't': '2026-12-15 00:00:00'})
        db.session.commit()
        es.provider_channels_changed({}, [self.pc])
        db.session.commit()
        self.assertEqual(len(self._guide()), 3)


class RowLeavesTests(_TwoAccounts):
    """One account's row of a stream another account still shows is hidden, shown again or
    deleted: the stream's guide is chosen again from the rows left, once the change has
    committed, without waiting for an import (dev/docs/BUGS.md 2026-12-21, guide of a
    shared stream)."""

    def setUp(self):
        super().setUp()
        self._import(self.b_src, _schedule('b.id', ['B News', 'B Film', 'B Sport']))
        self._import(self.a_src, _schedule('a.id', REAL))
        self.assertEqual(first_source(self.a_row), self.a_src.id)

    def _owed(self):
        db.session.expire_all()
        return db.session.get(ProviderChannel, self.pc).guide_resolve_owed

    def _hide(self, row, value):
        from app import channel_hiding
        db.session.get(Channel, row.id).hidden_override = value
        channel_hiding.recompute([row.id])
        db.session.commit()

    def test_hiding_one_row_moves_the_guide_to_the_rows_left(self):
        self._hide(self.a_row, True)
        self.assertTrue(self._owed())
        es.settle_owed_guides(False)
        db.session.expire_all()
        self.assertEqual(first_source(self.b_row), self.b_src.id)
        self.assertEqual({s for s, _t in self._guide()}, {self.b_src.id})
        self.assertFalse(self._owed())

    def test_showing_it_again_brings_its_source_back(self):
        self._hide(self.a_row, True)
        es.settle_owed_guides(False)
        self._hide(self.a_row, None)
        self.assertTrue(self._owed())
        es.settle_owed_guides(False)
        db.session.expire_all()
        self.assertEqual(first_source(self.a_row), self.a_src.id)

    def test_a_stream_with_one_row_owes_nothing(self):
        only = seed.make_channel(self.alpha, name='Film', epg_channel_id='film.id')
        db.session.commit()
        duplicate_streams.recompute()
        db.session.commit()
        self._hide(only, True)
        self.assertEqual(ProviderChannel.query.filter_by(guide_resolve_owed=True).count(), 0)

    def test_the_whole_table_pass_settles_what_it_owed(self):
        from app import channel_hiding
        db.session.get(Channel, self.a_row.id).hidden_override = True
        db.session.commit()
        self.assertTrue(channel_hiding.materialize('test').granted)
        db.session.expire_all()
        self.assertEqual(first_source(self.b_row), self.b_src.id)
        self.assertFalse(self._owed())

    def test_deleting_one_row_moves_the_guide_to_the_rows_left(self):
        from app.routes.channels import _delete_channel_rows
        _delete_channel_rows([self.a_row.id], set())
        duplicate_streams.recompute()
        db.session.commit()
        self.assertTrue(self._owed())
        es.settle_owed_guides(False)
        db.session.expire_all()
        self.assertEqual(first_source(self.b_row), self.b_src.id)
        self.assertEqual({s for s, _t in self._guide()}, {self.b_src.id})

    def test_deleting_an_account_moves_a_shared_streams_guide(self):
        """The guide started from a source of a third account that only Alpha read."""
        from app.routes.accounts import _delete_account_and_jobs
        gamma = seed.make_account(name='Gamma')
        g_src = make_epg_source(gamma)
        db.session.add(EpgSourceSubscription(source_id=g_src.id, account_id=self.alpha.id,
                                             priority=0))
        db.session.commit()
        self._import(g_src, _schedule('a.id', ['G News', 'G Film', 'G Sport']))
        self.assertEqual(first_source(self.a_row), g_src.id)
        with self.t.app.test_request_context():
            ok, _name = _delete_account_and_jobs(self.alpha.id)
            self.assertTrue(ok)
            from app.health_recompute import settle_owed_after_request
            settle_owed_after_request(self.t.app.logger)
        db.session.expire_all()
        self.assertEqual(first_source(self.b_row), self.b_src.id)
        self.assertEqual({s for s, _t in self._guide()}, {self.b_src.id})


class BackfillTests(_TwoAccounts):
    """The guide as migration 180 leaves it: the new tables empty, the old ones kept under
    migrations.GUIDE_TABLES_BEFORE_180 and keyed on channel rows."""

    def setUp(self):
        super().setUp()
        self.solo = seed.make_channel(self.alpha, name='Film', epg_channel_id='film.id')
        self.group = ChannelGroup(name='G', in_guide=False)
        db.session.add(self.group)
        db.session.flush()
        self.group.legacy_guide_listings_channel_id = self.b_row.id
        db.session.execute(text(migrations._BACKFILL_LEDGER_DDL))
        db.session.execute(
            text('INSERT OR REPLACE INTO migration_backfills (name, registered_at) VALUES (:n, :t)'),
            {'n': migrations._BF_PROVIDER_GUIDES, 't': '2026-12-15 00:00:00'})
        kept = migrations.GUIDE_TABLES_BEFORE_180
        listing = ('(id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, source_id INTEGER, '
                   'title VARCHAR(512) NOT NULL, sub_title VARCHAR(512), description TEXT, '
                   'start_time DATETIME NOT NULL, stop_time DATETIME NOT NULL, '
                   'category VARCHAR(255), rating VARCHAR(64), is_live BOOLEAN, is_new BOOLEAN)')
        db.session.execute(text(f'CREATE TABLE {kept["epg_entries"]} {listing}'))
        db.session.execute(text(f'CREATE TABLE {kept["epg_alternate_entries"]} {listing}'))
        db.session.execute(text(
            f'CREATE TABLE {kept["epg_channel_keys"]} (id INTEGER PRIMARY KEY, channel_id INTEGER, '
            'source_id INTEGER, "key" VARCHAR(255), origin VARCHAR(16), status VARCHAR(16), '
            'matched_on VARCHAR(512), created_at DATETIME, updated_at DATETIME)'))
        db.session.execute(text(
            f'CREATE TABLE {kept["epg_channel_stretches"]} (id INTEGER PRIMARY KEY, '
            'channel_id INTEGER, source_id INTEGER, position INTEGER, after_source_id INTEGER, '
            'outcome VARCHAR(20), updated_at DATETIME)'))
        self.base = datetime.utcnow().replace(microsecond=0) + timedelta(hours=1)
        # Each account's row holds its own copy of the stream's guide, from its own source.
        self._old('epg_entries', self.a_row, self.a_src, REAL)
        self._old('epg_entries', self.b_row, self.b_src, ['B News', 'B Film'])
        self._old('epg_alternate_entries', self.b_row, self.a_src, ['Stale copy'])
        self._old('epg_entries', self.solo, self.a_src, ['Film one', 'Film two', 'Film three'])
        for row, src in ((self.a_row, self.a_src), (self.b_row, self.b_src),
                         (self.solo, self.a_src)):
            db.session.execute(text('UPDATE channels SET epg_source_id = :s WHERE id = :c'),
                               {'s': src.id, 'c': row.id})
        db.session.execute(text(
            f'INSERT INTO {kept["epg_channel_keys"]} (channel_id, source_id, "key", origin, status) '
            "VALUES (:c, :s, 'beta.key', 'manual', 'accepted')"),
            {'c': self.b_row.id, 's': self.b_src.id})
        db.session.execute(text('UPDATE channels SET epg_source_override_id = :s WHERE id = :c'),
                           {'s': self.b_src.id, 'c': self.b_row.id})
        db.session.commit()

    def _old(self, table, row, source, titles):
        kept = migrations.GUIDE_TABLES_BEFORE_180[table]
        for i, title in enumerate(titles):
            start = self.base + timedelta(minutes=30 * i)
            db.session.execute(text(
                f'INSERT INTO {kept} (channel_id, source_id, title, start_time, stop_time) '
                'VALUES (:c, :s, :t, :a, :b)'),
                {'c': row.id, 's': source.id, 't': title, 'a': start,
                 'b': start + timedelta(minutes=30)})

    def _tables(self):
        return {r[0] for r in db.session.execute(text(
            "SELECT name FROM sqlite_master WHERE type = 'table'"))}

    def test_copies_of_one_stream_fold_into_one_guide(self):
        es.backfill_provider_guides({})
        db.session.expire_all()
        self.assertFalse(migrations.obligation_pending(migrations._BF_PROVIDER_GUIDES))
        self.assertFalse(set(migrations.GUIDE_TABLES_BEFORE_180.values()) & self._tables(),
                         'the kept tables go with the obligation')
        guide = self._guide()
        self.assertEqual({s for s, _t in guide}, {self.b_src.id},
                         'the override Beta\'s row carried is the channel\'s now')
        self.assertEqual([t for _s, t in guide], ['B News', 'B Film'])
        kept = {(e.source_id, e.title) for e in
                EpgAlternateEntry.query.filter_by(provider_channel_id=self.pc)}
        self.assertEqual(kept, {(self.a_src.id, t) for t in REAL},
                         'one row\'s listings per source: the carrier the key rule picks')
        self.assertEqual([e.title for e in EPGEntry.query.filter_by(
            provider_channel_id=pc(self.solo)).order_by(EPGEntry.start_time)],
            ['Film one', 'Film two', 'Film three'], 'a stream on one row keeps its guide')
        self.assertEqual(first_source(self.solo), self.a_src.id)

    def test_answers_and_the_pin_move_to_the_provider_channel(self):
        es.backfill_provider_guides({})
        db.session.expire_all()
        key = EpgChannelKey.query.one()
        self.assertEqual((key.provider_channel_id, key.source_id, key.key),
                         (self.pc, self.b_src.id, 'beta.key'))
        self.assertEqual(override(self.a_row), self.b_src.id)
        self.assertEqual(db.session.get(ChannelGroup, self.group.id)
                         .guide_listings_provider_channel_id, self.pc)

    def test_every_listing_is_carried_or_counted_as_dropped(self):
        """Before = carried + dropped, exactly (dev/changelog/2039): a listing with no source
        beside a first source, a listing of a channel row that is gone and the copy another
        row holds are each counted, so the upgrade's log line adds up."""
        kept = migrations.GUIDE_TABLES_BEFORE_180
        for table, cid, sid in (('epg_alternate_entries', self.a_row.id, None),
                                ('epg_entries', 987654, self.a_src.id)):
            db.session.execute(text(
                f'INSERT INTO {kept[table]} (channel_id, source_id, title, start_time, stop_time) '
                "VALUES (:c, :s, 'Orphan', :a, :b)"),
                {'c': cid, 's': sid, 'a': self.base, 'b': self.base + timedelta(minutes=30)})
        db.session.commit()
        before = sum(db.session.execute(text(f'SELECT COUNT(*) FROM {kept[t]}')).scalar()
                     for t in ('epg_entries', 'epg_alternate_entries'))
        with self.assertNoLogs('app.epg_sources', level='WARNING'):
            counts = es.backfill_provider_guides({})
        db.session.expire_all()
        after = EPGEntry.query.count() + EpgAlternateEntry.query.count()
        self.assertEqual(counts['before'], before)
        self.assertEqual(counts['carried'], after)
        self.assertEqual(before, after + counts['dropped'])
        self.assertEqual(counts['dropped'], 3, 'the stale copy, the sourceless one, the orphan')
        self.assertEqual(EpgAlternateEntry.query.filter_by(source_id=None).count(), 0)

    def test_a_key_keeps_the_times_it_was_given(self):
        kept = migrations.GUIDE_TABLES_BEFORE_180
        db.session.execute(text(
            f"UPDATE {kept['epg_channel_keys']} SET created_at = '2026-03-04 05:06:07.000000', "
            "updated_at = '2026-05-06 07:08:09.000000'"))
        db.session.commit()
        es.backfill_provider_guides({})
        db.session.expire_all()
        key = EpgChannelKey.query.one()
        self.assertEqual((key.created_at, key.updated_at),
                         (datetime(2026, 3, 4, 5, 6, 7), datetime(2026, 5, 6, 7, 8, 9)))

    def test_a_pin_on_a_row_that_is_gone_is_counted_and_said(self):
        self.group.legacy_guide_listings_channel_id = 987654
        db.session.commit()
        with self.assertLogs('app.epg_sources', level='WARNING') as logs:
            counts = es.backfill_provider_guides({})
        self.assertEqual(counts['pins_gone'], 1)
        self.assertTrue(any(f'#{self.group.id}' in line and 'no longer exists' in line
                            for line in logs.output), logs.output)
        db.session.expire_all()
        self.assertIsNone(db.session.get(ChannelGroup, self.group.id)
                          .guide_listings_provider_channel_id)

    def test_a_second_run_starts_again_from_the_kept_tables(self):
        """An attempt that died after writing: the new tables hold half a guide and the
        obligation still stands."""
        db.session.add(EPGEntry(provider_channel_id=self.pc, source_id=self.a_src.id,
                                title='Left by the first attempt', start_time=self.base,
                                stop_time=self.base + timedelta(minutes=30)))
        db.session.commit()
        with self.assertLogs('app.epg_sources', level='WARNING') as logs:
            es.backfill_provider_guides({})
        self.assertTrue(any('did not finish' in line for line in logs.output), logs.output)
        db.session.expire_all()
        self.assertEqual([t for _s, t in self._guide()], ['B News', 'B Film'])
        self.assertEqual(EPGEntry.query.count(), 5)

    def test_a_copy_whose_listings_have_ended_is_continued_by_the_other(self):
        """Alpha's copy of the stream's guide ended an hour ago; Beta's lists the same
        programs and four more hours. The two were never compared, and nothing of Alpha's is
        still to come to compare on, so the fold judges them over what is held: the guide
        starts with Alpha's and goes on with Beta's past its end. Without that 146 channels
        on a copy of prod showed an ended guide until the next import (dev/changelog/2039)."""
        kept = migrations.GUIDE_TABLES_BEFORE_180
        for table in ('epg_entries', 'epg_alternate_entries', 'epg_channel_keys'):
            db.session.execute(text(f'DELETE FROM {kept[table]}'))
        db.session.execute(text('UPDATE channels SET epg_source_override_id = NULL'))
        ended = datetime.utcnow().replace(microsecond=0) - timedelta(hours=1)
        shared = [f'Program {i}' for i in range(8)]
        stamp = '%Y-%m-%d %H:%M:%S.%f'

        def old(row, source, titles, first_start):
            for i, title in enumerate(titles):
                start = first_start + timedelta(minutes=30 * i)
                db.session.execute(text(
                    f'INSERT INTO {kept["epg_entries"]} (channel_id, source_id, title, start_time, '
                    'stop_time) VALUES (:c, :s, :t, :a, :b)'),
                    # As the ORM stored them: a seam is compared as text.
                    {'c': row.id, 's': source.id, 't': title, 'a': start.strftime(stamp),
                     'b': (start + timedelta(minutes=30)).strftime(stamp)})
        first_start = ended - timedelta(minutes=30 * len(shared))
        old(self.a_row, self.a_src, shared, first_start)
        old(self.b_row, self.b_src, shared + [f'Later {i}' for i in range(8)], first_start)
        db.session.commit()
        es.backfill_provider_guides({})
        db.session.expire_all()
        guide = self._guide()
        self.assertEqual([t for _s, t in guide], shared + [f'Later {i}' for i in range(8)])
        self.assertEqual({s for s, t in guide if t.startswith('Later')}, {self.b_src.id})
        self.assertEqual({s for s, t in guide if t.startswith('Program')}, {self.a_src.id})

    def test_it_does_nothing_once_discharged(self):
        es.backfill_provider_guides({})
        before = EPGEntry.query.count()
        es.backfill_provider_guides({})
        self.assertEqual(EPGEntry.query.count(), before)


class Migration180Tests(unittest.TestCase):
    """Migration 180 keeps a guide table aside under its GUIDE_TABLES_BEFORE_180 name and
    never drops one that is there (dev/changelog/2039)."""

    OLD_KEYS = ('CREATE TABLE epg_channel_keys (id INTEGER PRIMARY KEY, channel_id INTEGER, '
                'source_id INTEGER, "key" VARCHAR(255), origin VARCHAR(16), status VARCHAR(16), '
                'matched_on VARCHAR(512), created_at DATETIME, updated_at DATETIME)')

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.conn = db.engine.raw_connection()
        self.cur = self.conn.cursor()
        self.kept = migrations.GUIDE_TABLES_BEFORE_180['epg_channel_keys']
        # The keys table as 179 left it, holding one answer.
        self.cur.execute('DROP TABLE epg_channel_keys')
        self.cur.execute(self.OLD_KEYS)
        self.cur.execute("INSERT INTO epg_channel_keys (channel_id, source_id, \"key\") "
                         "VALUES (5, 1, 'as.it.was')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.t.cleanup()

    def _keys(self, table):
        return [r[0] for r in self.cur.execute(f'SELECT "key" FROM {table}').fetchall()]

    def _columns(self, table):
        return {r[1] for r in self.cur.execute(f'PRAGMA table_info({table})').fetchall()}

    def test_the_table_as_it_was_is_kept_and_a_second_run_leaves_it(self):
        migrations._m180_provider_guides(self.conn, self.cur)
        self.assertEqual(self._keys(self.kept), ['as.it.was'])
        self.assertIn('provider_channel_id', self._columns('epg_channel_keys'))
        self.assertEqual(self._keys('epg_channel_keys'), [])
        migrations._m180_provider_guides(self.conn, self.cur)
        self.assertEqual(self._keys(self.kept), ['as.it.was'])
        self.assertTrue(migrations.obligation_pending(migrations._BF_PROVIDER_GUIDES))

    def test_a_kept_table_beside_the_old_one_stops_the_step_and_loses_neither(self):
        self.cur.execute(self.OLD_KEYS.replace('epg_channel_keys', self.kept, 1))
        self.cur.execute(f"INSERT INTO {self.kept} (channel_id, source_id, \"key\") "
                         "VALUES (6, 1, 'kept.earlier')")
        self.conn.commit()
        with self.assertRaises(RuntimeError) as raised:
            migrations._m180_provider_guides(self.conn, self.cur)
        self.assertIn(f'epg_channel_keys and {self.kept}', str(raised.exception))
        self.assertIn('Nothing was changed', str(raised.exception))
        self.assertEqual(self._keys(self.kept), ['kept.earlier'])
        self.assertEqual(self._keys('epg_channel_keys'), ['as.it.was'])
        self.assertIn('channel_id', self._columns('epg_channel_keys'))


if __name__ == '__main__':
    unittest.main()
