"""seed.make_channels() makes what make_channel() makes one row at a time (dev/changelog/2058).

The batch helper writes a lot of channel rows in three flushes, and the scaling seeds that use
it are only measuring what they think they measure while the rows are the same ones. Each
case seeds the same list both ways, in two throwaway apps, and compares every column of the
rows and of their provider channels.
"""
import os
import sys
import unittest

from sqlalchemy import inspect

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app.database import Channel, ProviderChannel  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402

# Written by the clock as each row is made, so two runs never agree on them.
_CLOCK_COLUMNS = {'first_seen_at', 'created_at', 'updated_at', 'added_at'}


def _rows():
    """Every kind of row the helper treats on its own: a bare name, its own guide row, an
    answer about the channel, no provider channel, a stream id of its own followed by a
    counted one, a guide source, and a provider channel the caller names."""
    return [
        'Plain',
        dict(name='Guide row', in_guide=True, category_name='News'),
        dict(name='With a note', notes='a note', test_enabled=False),
        dict(name='No provider channel', provider_channel=False),
        dict(name='Own stream id', stream_id=500),
        'Counted after it',
        dict(name='Guide source', epg_source_id='SOURCE', epg_channel_id=None),
        dict(name='Named stream', provider_channel_id='NAMED', in_guide=True, notes='kept'),
    ]


def _resolve(row, src_id, pc_id):
    if isinstance(row, str):
        return row
    row = dict(row)
    if row.get('epg_source_id') == 'SOURCE':
        row['epg_source_id'] = src_id
    if row.get('provider_channel_id') == 'NAMED':
        row['provider_channel_id'] = pc_id
    return row


def _snapshot(model, ids):
    cols = [a.key for a in inspect(model).column_attrs if a.key not in _CLOCK_COLUMNS]
    by_id = {r.id: r for r in model.query.filter(model.id.in_(ids)).all()}
    return [{c: getattr(by_id[i], c) for c in cols} for i in ids]


def _seed(batch):
    acc = seed.make_account()
    seed.make_channel(acc, name='Already there')
    src = seed.make_epg_source(acc)
    named = seed._new_provider_channel(None)
    rows = [_resolve(r, src.id, named.id) for r in _rows()]
    if batch:
        made = seed.make_channels(acc, rows, last_seen_at=None)
    else:
        made = [seed.make_channel(acc, **dict({'name': r} if isinstance(r, str) else r,
                                              last_seen_at=None)) for r in rows]
    db.session.commit()
    ids = [ch.id for ch in made]
    pc_ids = sorted({ch.provider_channel_id for ch in made if ch.provider_channel_id})
    return _snapshot(Channel, ids), _snapshot(ProviderChannel, pc_ids)


class MakeChannelsTests(unittest.TestCase):

    def _both(self):
        out = []
        for batch in (False, True):
            t = make_test_app()
            try:
                out.append(_seed(batch))
            finally:
                t.cleanup()
        return out

    def test_a_batch_makes_the_rows_and_provider_channels_one_at_a_time_makes(self):
        """make_channels() leaves every column of every row and of every provider channel as
        the same rows made by make_channel() in order would: stream ids counted across the
        batch, each row's own provider channel led by it, a row's answers and guide source
        on its provider channel, none for a row that asked for none, and a provider channel
        the caller named kept with the answers written on it."""
        (one_rows, one_pcs), (rows, pcs) = self._both()
        self.assertEqual(rows, one_rows)
        self.assertEqual(pcs, one_pcs)
        # make_channel() is a batch of one, so the two agreeing says nothing about what
        # either writes: what a row at a time wrote before the batch helper is spelled out.
        self.assertEqual([r['stream_id'] for r in rows], [2, 3, 4, 5, 500, 7, 8, 9])
        self.assertIsNone(rows[3]['provider_channel_id'])
        pc = {p['id']: p for p in pcs}
        own = [pc[r['provider_channel_id']] for r in rows[:3] + rows[4:7]]
        self.assertEqual([p['lead_channel_id'] for p in own], [r['id'] for r in rows[:3] + rows[4:7]])
        self.assertEqual((pc[rows[1]['provider_channel_id']]['in_guide'],
                          pc[rows[1]['provider_channel_id']]['guide_sort_order']), (True, 3))
        self.assertEqual((pc[rows[2]['provider_channel_id']]['notes'],
                          pc[rows[2]['provider_channel_id']]['test_enabled']), ('a note', False))
        self.assertIsNotNone(pc[rows[6]['provider_channel_id']]['epg_source_id'])
        self.assertFalse(pc[rows[0]['provider_channel_id']]['in_guide'])
        named = pc[rows[7]['provider_channel_id']]
        self.assertIsNone(named['lead_channel_id'])
        self.assertEqual((named['in_guide'], named['guide_sort_order'], named['notes']),
                         (True, 9, 'kept'))
        self.assertEqual(len(pcs), 7)

    def test_the_first_provider_channel_of_a_database_starts_far_from_channel_ids(self):
        """A batch that makes a database's first provider channels starts them at
        FIXTURE_PROVIDER_CHANNEL_BASE and numbers the rest on from it, in row order, each
        led by its own row."""
        t = make_test_app()
        try:
            acc = seed.make_account()
            made = seed.make_channels(acc, ['a', 'b', 'c'])
            db.session.commit()
            base = seed.FIXTURE_PROVIDER_CHANNEL_BASE
            self.assertEqual([ch.provider_channel_id for ch in made], [base, base + 1, base + 2])
            self.assertEqual([db.session.get(ProviderChannel, ch.provider_channel_id).lead_channel_id
                              for ch in made], [ch.id for ch in made])
        finally:
            t.cleanup()


if __name__ == '__main__':
    unittest.main()
