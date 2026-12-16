"""Shared rigs for the lineup tests (dev/changelog/2046, 2051): `line()`, one parsed line of a
lineup file as `provider_lineups.store_lines()` takes it, and `LineupCase`, a provider with two
accounts, an account on no provider and the helpers that seed lineups over them."""
import json
import unittest
from datetime import datetime

from app import db, duplicate_streams
from app import account_links as links
from app import provider_lineups as pl
from app.database import ProviderLineupEntry
from tests.support import seed
from tests.support.app import make_test_app


def line(sid, name, category='News', file_id=None, guide_id=None, logo=None, tags=None):
    return {'file_id': file_id, 'stream_key': None if sid is None else str(sid), 'name': name,
            'category': category, 'logo_url': logo, 'guide_id': guide_id,
            'tags': json.dumps(tags, sort_keys=True) if tags else None}


class LineupCase(unittest.TestCase):
    """alpha and bravo are two accounts on the provider Northwind; solo is on none."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.client = self.t.app.test_client()
        self.now = datetime.utcnow()
        self.alpha = seed.make_account(name='northwind-alpha', last_sync_at=self.now)
        self.bravo = seed.make_account(name='northwind-bravo', last_sync_at=self.now)
        self.solo = seed.make_account(name='solo', last_sync_at=self.now)
        db.session.commit()
        self.northwind = links.create_provider('Northwind', [self.alpha.id, self.bravo.id])[0]
        db.session.expire_all()
        self.owner = pl.provider_owner(self.northwind.id)

    def channel(self, account, sid, name=None):
        ch = seed.make_channel(account, name=name or f'{account.name} {sid}',
                               last_seen_at=self.now, provider_channel=False)
        ch.stream_url = ch.raw_stream_url = f'http://{account.name}.example/live/u/p/{sid}.ts'
        ch.provider_stream_id = str(sid)
        return ch

    def fold(self):
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()

    def lineup(self, name='Curated', owner=None, **kw):
        lu = pl.add(owner or self.owner, name, f'https://lists.example/{name}/secret-token', **kw)
        db.session.commit()
        return lu

    def store(self, lineup, lines):
        result = pl.store_lines(lineup, lines)
        db.session.commit()
        db.session.expire_all()
        return result

    def seeded(self):
        """Streams 10 and 11 on both accounts, 12 on alpha only, 13 on neither; a lineup
        listing 10 under News and Sports, 11 and 13 under Sports, a divider, and 12 hidden by
        hand."""
        for sid in (10, 11):
            self.channel(self.alpha, sid)
            self.channel(self.bravo, sid)
        self.channel(self.alpha, 12)
        self.channel(self.alpha, 14)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'News One', 'News'), line(None, '### SPORTS ###', 'Sports'),
                        line(10, 'News One (Sports)', 'Sports'), line(11, 'Sports Two', 'Sports'),
                        line(13, 'Sports Three', 'Sports'), line(12, 'Kids', 'Kids')])
        kids = ProviderLineupEntry.query.filter_by(lineup_id=lu.id, name='Kids').one()
        pl.set_entry_hidden_override(kids, True)
        db.session.commit()
        db.session.expire_all()
        return lu
