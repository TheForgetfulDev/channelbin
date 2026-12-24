"""An EPG import replaces a channel's listings in one transaction, so nobody reads a channel
with no guide, or with two, while it runs (dev/changelog/2284), and drops the ended listings
of a channel that now reads another schedule in the file (dev/changelog/2285).

The import used to delete everything the source held in the window and then insert the new
file, which left a large guide's channels empty for minutes.

  - SwapTests: at every commit of an import each channel holds its whole old schedule or its
    whole new one; a channel the file dropped is cleared; ids only ever grow.
  - ArrivingTests: a channel that moves to the source being imported keeps its old guide
    until the new listings are in, a cancel included.
  - MovedChannelTests: one with a time offset is never doubled where another source
    continues its guide.
  - ClearRunTests: how many rows one delete of dropped listings takes.
  - InterleavedFileTests: a file sorted by time ends with the right listings whatever is
    held in memory, and is never doubled.
  - AnotherScheduleTests: which changes of schedule drop the ended listings.

No network: runs import_source against a throwaway temp SQLite DB.
"""
import os
import sys
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import event, func  # noqa: E402

from app import accounts, db  # noqa: E402
from app.accounts import import_source, reads_another_schedule  # noqa: E402
from app.database import (ChannelEvent, EPGEntry, EpgAlternateEntry, EpgSource,  # noqa: E402
                          EpgSourceSubscription, CHANNEL_EPG_SOURCE_CHANGED)
from app.epg_sources import set_channel_offset  # noqa: E402
from tests.support import make_test_app, seed  # noqa: E402
from tests.support.guide import first_source, pc  # noqa: E402
from tests.support.seed import make_epg_source  # noqa: E402

CFG = {'sync': {'epg_collapse_threshold_percent': 0}}
IDS = ('one.test', 'two.test', 'three.test')


def _xml(programs, base):
    """programs: (xml id, minutes from `base`, title), half an hour each, in file order."""
    out = ['<?xml version="1.0" encoding="UTF-8"?><tv>']
    for xml_id, offset, title in programs:
        start = base + timedelta(minutes=offset)
        out.append(f'<programme start="{start:%Y%m%d%H%M%S} +0000" '
                   f'stop="{start + timedelta(minutes=30):%Y%m%d%H%M%S} +0000" '
                   f'channel="{xml_id}"><title>{title}</title></programme>')
    return (''.join(out) + '</tv>').encode()


def _by_channel(label, n=6, start=60):
    return [(x, start + i * 30, f'{label} {x} {i}') for x in IDS for i in range(n)]


class _Case(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        self.base = datetime.utcnow().replace(second=0, microsecond=0)
        self.acct = seed.make_account(name='Alpha')
        self.src = make_epg_source(self.acct)
        self.chans = {}
        for i, x in enumerate(IDS):
            ch = seed.make_channel(self.acct, name=x.split('.')[0].title(), stream_id=100 + i)
            ch.epg_channel_id = x
            self.chans[x] = ch
        db.session.commit()
        self.pcs = {x: pc(ch) for x, ch in self.chans.items()}
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _import(self, programs):
        out = import_source(db.session.get(EpgSource, self.src.id), _xml(programs, self.base),
                            epg_days=3, cfg=CFG)
        db.session.expire_all()
        self.assertIsNone(out[1])
        return out[0]

    def _second_source(self, priority):
        src = EpgSource(kind='url', owner_account_id=self.acct.id, name='Second',
                        url='http://second.test/epg.xml')
        db.session.add(src)
        db.session.flush()
        db.session.add(EpgSourceSubscription(source_id=src.id, account_id=self.acct.id,
                                             priority=priority))
        db.session.commit()
        return src

    def _titles(self, xml_id):
        return [t for (t,) in db.session.query(EPGEntry.title).filter_by(
            provider_channel_id=self.pcs[xml_id]).order_by(EPGEntry.start_time, EPGEntry.id)]

    def _watch(self, programs):
        """Import, returning what each channel held at every commit: [{xml id: titles}]."""
        import sqlite3
        path = db.engine.url.database
        seen = []

        def look(conn):
            # A second connection reads what is committed, which is what a page would see.
            other = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
            try:
                seen.append({x: [t for (t,) in other.execute(
                    'SELECT title FROM epg_entries WHERE provider_channel_id = ? '
                    'ORDER BY start_time, id', (pid,))] for x, pid in self.pcs.items()})
            finally:
                other.close()

        # Fired before each commit lands, so each look is what the one before it left.
        # Every engine: an import commits on the background one.
        engines = list(db.engines.values())
        for engine in engines:
            event.listen(engine, 'commit', look)
        try:
            self._import(programs)
        finally:
            for engine in engines:
                event.remove(engine, 'commit', look)
        look(None)
        return seen


class SwapTests(_Case):

    def test_a_channel_holds_its_old_schedule_or_its_new_one_throughout(self):
        self._import(_by_channel('Old'))
        new = _by_channel('New')
        with mock.patch.object(accounts, 'SWAP_ROWS', 1):      # one channel a transaction
            seen = self._watch(new)
        half_way = 0
        for state in seen:
            for x, titles in state.items():
                self.assertIn(titles, ([f'Old {x} {i}' for i in range(6)],
                                       [f'New {x} {i}' for i in range(6)]))
            half_way += len({t[0][:3] for t in state.values()}) == 2
        self.assertGreater(half_way, 0, 'the import was never seen between two channels')
        self.assertEqual(self._titles(IDS[0]), [f'New {IDS[0]} {i}' for i in range(6)])

    def test_a_channel_the_file_no_longer_lists_is_cleared(self):
        self._import(_by_channel('Old'))
        self._import([p for p in _by_channel('New') if p[0] != 'two.test'])
        self.assertEqual(self._titles('two.test'), [])
        self.assertEqual(len(self._titles('one.test')), 6)

    def test_ids_only_grow(self):
        """The search index reads the highest id to tell whether it is current, and SQLite
        gives a deleted top id out again."""
        for label in ('A', 'B', 'C'):
            before = db.session.query(func.max(EPGEntry.id)).scalar() or 0
            self._import(_by_channel(label, n=4 if label == 'B' else 6))
            self.assertGreater(db.session.query(func.min(EPGEntry.id)).scalar(), before, label)

    def test_ids_grow_past_a_channel_the_file_dropped(self):
        self._import(_by_channel('A'))
        before = db.session.query(func.max(EPGEntry.id)).scalar()
        self._import([p for p in _by_channel('B') if p[0] != IDS[-1]])   # it held the top ids
        self.assertGreater(db.session.query(func.min(EPGEntry.id)).scalar(), before)

    def test_a_second_import_of_the_same_file_changes_nothing_a_reader_sees(self):
        self._import(_by_channel('Same'))
        self._import(_by_channel('Same'))
        for x in IDS:
            self.assertEqual(self._titles(x), [f'Same {x} {i}' for i in range(6)])
        self.assertEqual(EpgAlternateEntry.query.count(), 0)


class ArrivingTests(_Case):
    """A channel whose guide moves to the source being imported: a source added at the top of
    the order, on its first refresh."""

    def setUp(self):
        super().setUp()
        self._import(_by_channel('Old'))
        self.first, self.src = self.src, self._second_source(priority=0)

    def test_it_keeps_its_guide_until_its_new_listings_are_in(self):
        with mock.patch.object(accounts, 'SWAP_ROWS', 1):
            seen = self._watch(_by_channel('New'))
        for state in seen:
            for x, titles in state.items():
                self.assertIn(titles, ([f'Old {x} {i}' for i in range(6)],
                                       [f'New {x} {i}' for i in range(6)]))
        self.assertEqual({first_source(ch) for ch in self.chans.values()}, {self.src.id})
        self.assertEqual(ChannelEvent.query.filter_by(
            event_type=CHANNEL_EPG_SOURCE_CHANGED).count(), 3)
        self.assertEqual(EpgAlternateEntry.query.filter_by(source_id=self.first.id).count(), 18)

    def test_a_cancel_leaves_the_channels_it_had_not_reached_as_they_were(self):
        stop = threading.Event()

        def written_one(*a):
            if EPGEntry.query.filter_by(source_id=self.src.id).count():
                stop.set()

        many = [(x, 1 + i, f'New {x} {i}') for x in IDS for i in range(600)]
        with mock.patch.object(accounts, 'SWAP_ROWS', 1), \
                mock.patch.object(accounts, '_set_sync_progress', side_effect=written_one), \
                self.assertRaises(accounts.SyncCancelled):
            import_source(db.session.get(EpgSource, self.src.id), _xml(many, self.base),
                          epg_days=3, cfg=CFG, stop_event=stop)
        db.session.expire_all()
        self.assertEqual(len(self._titles('one.test')), 600)
        self.assertEqual(self._titles('three.test'), [f'Old three.test {i}' for i in range(6)])
        self.assertEqual(first_source(self.chans['three.test']), self.first.id)


class MovedChannelTests(_Case):

    def test_a_channel_moved_earlier_is_never_doubled_where_another_source_continues_it(self):
        """The scan pass measured the plain window; a moved channel is read past its end."""
        shows = [('one.test', 30 * i, f'Show {i}') for i in range(200)]
        self._import(shows)
        second = self._second_source(priority=5)
        set_channel_offset(self.chans['one.test'], db.session.get(EpgSource, self.src.id), -180,
                           case_sensitive=False)
        db.session.commit()
        first, self.src = self.src, second
        self._import([(x, m - 180, t) for x, m, t in shows])
        self.src = first
        pid = self.pcs['one.test']
        self.assertGreater(EPGEntry.query.filter_by(provider_channel_id=pid,
                                                    source_id=second.id).count(), 0)
        before = db.session.query(func.max(EPGEntry.id)).scalar()
        with mock.patch.object(accounts, 'place_stretches', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):      # as the import leaves it before placing
                self._import(shows)
        db.session.rollback()
        starts = [e.start_time for e in EPGEntry.query.filter_by(provider_channel_id=pid)]
        self.assertEqual(len(starts), len(set(starts)))
        # The other source's rows held the highest ids and left in the same transaction.
        self.assertGreater(db.session.query(func.min(EPGEntry.id)).filter(
            EPGEntry.source_id == first.id, EPGEntry.start_time >= self.base).scalar(), before)


class ClearRunTests(unittest.TestCase):

    def test_a_run_is_bounded_and_near_together_unless_it_is_few(self):
        with mock.patch.object(accounts, 'EPG_IMPORT_DELETE_ID_SPAN', 10), \
                mock.patch.object(accounts, 'SWAP_SCATTERED_ROWS', 3):
            self.assertEqual(accounts._id_runs([]), [])
            dense = accounts._id_runs(list(range(1, 26)))
            self.assertEqual([len(r) for r in dense], [10, 10, 5])
            self.assertEqual(accounts._id_runs([1, 50, 100, 150, 200]),
                             [[1, 50, 100], [150, 200]])


class InterleavedFileTests(_Case):

    def _by_time(self, label):
        return sorted(_by_channel(label), key=lambda p: p[1])

    def test_a_file_sorted_by_time_is_swapped_whole(self):
        self._import(_by_channel('Old'))
        for state in self._watch(self._by_time('New')):
            for x, titles in state.items():
                self.assertEqual(len(titles), 6, titles)

    def test_past_the_memory_limit_the_end_state_is_the_same_and_nothing_is_doubled(self):
        self._import(_by_channel('Old'))
        with mock.patch.object(accounts, 'SWAP_MAX_HELD_PROGRAMS', 4), \
                mock.patch.object(accounts, 'SWAP_ROWS', 1):
            seen = self._watch(self._by_time('New'))
        for state in seen:
            for x, titles in state.items():
                self.assertEqual(len({t[:3] for t in titles}), 1, titles)
        for x in IDS:
            self.assertEqual(self._titles(x), [f'New {x} {i}' for i in range(6)])


class AnotherScheduleTests(_Case):

    def _with_aired(self, label, ahead):
        """An import whose first listings have all ended by the next one."""
        self._import(ahead)
        for x, pid in self.pcs.items():
            start = self.base - timedelta(hours=30)
            for i in range(2):
                db.session.add(EPGEntry(
                    provider_channel_id=pid, source_id=self.src.id, title=f'{label} aired {i}',
                    start_time=start + timedelta(minutes=30 * i),
                    stop_time=start + timedelta(minutes=30 * (i + 1))))
        db.session.commit()

    def test_a_channel_reading_another_schedule_drops_the_old_ones_ended_listings(self):
        self._with_aired('News', _by_channel('News'))
        new = [(x, o, t if x != 'two.test' else f'Film {i}')
               for i, (x, o, t) in enumerate(_by_channel('News'))]
        self._import(new)
        self.assertFalse([t for t in self._titles('two.test') if 'aired' in t])
        self.assertEqual(self._titles('one.test')[:2], ['News aired 0', 'News aired 1'])

    def test_the_rule(self):
        t = [self.base + timedelta(minutes=30 * i) for i in range(20)]
        a = [(x, f'A{i}') for i, x in enumerate(t)]
        b = [(x, f'B{i}') for i, x in enumerate(t)]
        self.assertTrue(reads_another_schedule(a, b))
        self.assertFalse(reads_another_schedule(a, a))
        # Half re-listed under new titles is a file corrected, not another channel.
        self.assertFalse(reads_another_schedule(a, a[:10] + b[10:]))
        # Only the hours both cover are judged, and three of them are too few.
        self.assertFalse(reads_another_schedule(a[:10], a[8:]))
        self.assertFalse(reads_another_schedule(a[:3], b[:3]))
        self.assertFalse(reads_another_schedule([], b))
        # The same programs an hour on: the source corrected its clock.
        self.assertFalse(reads_another_schedule(a, [(x + timedelta(hours=1), n) for x, n in a]))
        self.assertFalse(reads_another_schedule(a, []))


if __name__ == '__main__':
    unittest.main()
