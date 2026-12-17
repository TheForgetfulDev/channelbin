"""A lineup refreshed over real HTTP from a simulated curator's playlist
(dev/changelog/2046, DESIGN-provider-lineups.md 4 and 12).

The file is shaped like the real ones: its stream URLs name a host and a login that serve
nothing, some streams are listed twice, a few are on no subscription, one line has no stream
id, and every line carries the file's own id and tags no column holds. The subscription is a
simulated Xtream panel on the same backend, synced through the real client.

  python3 -m unittest tests.test_sim_provider_lineups
"""
import os
import sys
import threading
import unittest
from datetime import timedelta

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, duplicate_streams, lineup_conversion  # noqa: E402
from app import account_links as links  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from app.accounts import _do_sync  # noqa: E402
from app.database import (Account, AccountLogin, AccountSyncLog, Channel,  # noqa: E402
                          M3uAccount, ProviderChannel, ProviderLineup,
                          ProviderLineupEntry, ProviderLineupEvent, XtreamAccount,
                          LINEUP_REFRESH_OK)
from sim import load_world, serve_for_test  # noqa: E402
from sim.lineup import (CURATED_REPEAT_CATEGORY, CURATED_UNCARRIED, TRIPLET_KINDS,  # noqa: E402
                        curated_host)
from tests.support import make_test_app  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SMALL = os.path.join(ROOT, 'sim', 'worlds', 'small.yaml')
SITE = 'harbor-picks'


def _world():
    with open(SMALL, encoding='utf-8') as fh:
        data = yaml.safe_load(fh)
    data['guide_sites'].append({'name': SITE, 'backends': ['harbor'], 'coverage': 0.6,
                                'playlist': True})
    return load_world(data)


class CuratedPlaylistTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)
        self.world = _world()
        self.sim = serve_for_test(self, self.world)
        view = self.sim.account('harbor-tv')
        self.account = XtreamAccount(name='Harbor TV', base_url=view.base_url,
                                     username=view.username, password=view.password, status='OK')
        db.session.add(self.account)
        db.session.commit()
        self.provider = links.create_provider('Harbor', [self.account.id])[0]
        self.owner = pl.provider_owner(self.provider.id)
        self.sync()
        lineup = pl.add(self.owner, 'Harbor Picks', self.sim.curated_playlist_url(SITE))
        db.session.commit()
        self.lineup_id = lineup.id

    def sync(self):
        _do_sync(self.account.id, threading.Event())
        db.session.expire_all()
        log = (AccountSyncLog.query.filter_by(account_id=self.account.id)
               .order_by(AccountSyncLog.id.desc()).first())
        self.assertEqual(log.status, 'SUCCESS', log.error_message)

    def refresh(self):
        result = pl.refresh(self.lineup_id)
        db.session.expire_all()
        self.assertEqual(result.status, LINEUP_REFRESH_OK, result.message)
        return db.session.get(ProviderLineup, self.lineup_id)

    def entries(self):
        return (ProviderLineupEntry.query.filter_by(lineup_id=self.lineup_id)
                .order_by(ProviderLineupEntry.position).all())

    def test_the_file_is_stored_as_it_is_and_matched_by_stream_id_alone(self):
        served = self.world.site_lineups[SITE].playlist
        self.assertGreater(len(served), 30)
        lineup = self.refresh()
        entries = self.entries()
        self.assertEqual(lineup.entry_count, len(served))
        self.assertEqual(len(entries), len(served))

        self.assertEqual(lineup.no_id_count, 1)
        self.assertEqual(lineup.uncarried_count, CURATED_UNCARRIED)
        on_panel = {str(r.channel.stream_id) for r in self.world.panel_lineups['harbor-tv'].rows
                    if r.channel.kind in TRIPLET_KINDS}
        listed = {e.stream_key for e in entries if e.stream_key}
        self.assertEqual(lineup.carried_count, len(listed & on_panel))
        self.assertEqual(lineup.carried_count + lineup.uncarried_count, len(listed))

        by_key = {}
        for e in entries:
            if e.stream_key:
                by_key.setdefault(e.stream_key, []).append(e)
        twice = [rows for rows in by_key.values() if len(rows) > 1]
        self.assertTrue(twice, 'the playlist repeats no stream')
        for rows in twice:
            self.assertEqual(len({e.provider_channel_id for e in rows}), 1)
            self.assertIn(CURATED_REPEAT_CATEGORY, {e.category for e in rows})
            pc = db.session.get(ProviderChannel, rows[0].provider_channel_id)
            self.assertEqual(pc.name, min(rows, key=lambda e: e.position).name)
            self.assertTrue(pc.listed)

        for e in entries:
            row = Channel.query.filter_by(provider_channel_id=e.provider_channel_id).first() \
                if e.provider_channel_id else None
            if e.carried:
                self.assertEqual(row.provider_stream_id, e.stream_key)
            elif e.stream_key:
                pc = db.session.get(ProviderChannel, e.provider_channel_id)
                self.assertEqual((pc.carried, pc.stream_key, pc.name), (False, e.stream_key, e.name))
                self.assertIsNone(row)
            else:
                self.assertIsNone(e.provider_channel_id)

        self.assertTrue(all(e.file_id for e in entries))
        self.assertEqual(len({e.file_id for e in entries}), len(entries))
        self.assertTrue(all('tvg-chno' in e.tags and 'curator-kind' in e.tags for e in entries))
        self.assertTrue(any(e.guide_id for e in entries))
        everything = ' '.join(str(v) for e in entries for v in vars(e).values())
        for dropped in (curated_host(self.world.guide_sites[SITE]), 'listuser', 'listpass'):
            self.assertNotIn(dropped, everything)

    def test_the_same_file_added_as_an_account_becomes_the_same_lineup(self):
        """The file synced as an M3U account that streams through the subscription's login,
        as people had to add one before lineups: the conversion makes its entries from the
        rows held, and the first real refresh finds nearly every one of them again."""
        pl.delete_lineup(db.session.get(ProviderLineup, self.lineup_id))
        site = M3uAccount(name='Harbor Picks', status='OK',
                          m3u_url=self.sim.curated_playlist_url(SITE))
        db.session.add(site)
        db.session.commit()
        site_id = site.id
        links.move_account_provider(site_id, self.provider.id)
        mine, self.account = self.account, site
        self.sync()
        self.account = db.session.get(XtreamAccount, mine.id)
        login = AccountLogin.query.filter_by(account_id=mine.id).first().login_id
        links.share_login(login, site_id)
        for row in AccountLogin.query.filter(AccountLogin.account_id == site_id,
                                             AccountLogin.login_id != login).all():
            links.set_login_enabled(site_id, row.login_id, False)
        db.session.expire_all()
        self.assertTrue(lineup_conversion.is_list(lineup_conversion.facts_for(site_id)))
        rows = Channel.query.filter_by(account_id=site_id).count()

        lineup_conversion.start(site_id)
        self.assertEqual(lineup_conversion.run_pending(self.t.app), 0)
        db.session.expire_all()
        self.assertIsNone(db.session.get(Account, site_id))
        lineup = ProviderLineup.query.one()
        self.lineup_id = lineup.id
        made = {e.id: e.stream_key for e in self.entries()}
        self.assertEqual(len(made), rows)
        self.assertGreater(lineup.carried_count, 0)
        self.assertEqual(Channel.query.filter_by(account_id=mine.id).count(),
                         Channel.query.count())

        self.refresh()
        after = {e.id: e.stream_key for e in self.entries()}
        self.assertEqual(len(after), len(self.world.site_lineups[SITE].playlist))
        self.assertEqual({i: k for i, k in after.items() if i in made}, made)

    def test_a_second_refresh_of_the_same_file_changes_nothing(self):
        self.refresh()
        before = [(e.id, e.position, e.name, e.provider_channel_id) for e in self.entries()]
        events = ProviderLineupEvent.query.count()
        self.refresh()
        self.assertEqual([(e.id, e.position, e.name, e.provider_channel_id)
                          for e in self.entries()], before)
        kinds = [e.kind for e in ProviderLineupEvent.query.filter(
            ProviderLineupEvent.id > 0).order_by(ProviderLineupEvent.id)][events:]
        self.assertEqual(kinds, [pl.EVENT_REFRESHED])

    def test_a_stream_that_leaves_the_subscription_and_comes_back(self):
        lineup = self.refresh()
        carried = lineup.carried_count
        was = {e.id: e.provider_channel_id for e in self.entries()}
        fault = self.sim.inject('lineup_change', 'harbor-tv', drop=0.3)
        still = {str(r.channel.stream_id) for r in self.sim.view('harbor-tv').rows}
        left = {e.stream_key for e in self.entries() if e.carried and e.stream_key not in still}
        self.assertTrue(left, 'the fault dropped nothing the playlist lists')

        self.sync()
        self.assertEqual(db.session.get(ProviderLineup, self.lineup_id).carried_count, carried,
                         'a row one sync missed is not yet missing from the feed')
        # A stream is carried until every row of it has been missing from its account's feed
        # for sync.channel_missing_after_days (provider_channels._write_facts()): the days
        # pass here.
        Channel.query.filter(Channel.provider_stream_id.in_(left)).update(
            {Channel.last_seen_at: Channel.last_seen_at - timedelta(days=30)},
            synchronize_session=False)
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()
        lineup = db.session.get(ProviderLineup, self.lineup_id)
        self.assertEqual(lineup.carried_count, carried - len(left))
        self.assertEqual(lineup.uncarried_count, CURATED_UNCARRIED + len(left))
        for e in self.entries():
            if e.stream_key in left:
                self.assertIs(e.carried, False)
                self.assertEqual(e.provider_channel_id, was[e.id])
        gone = ProviderLineupEvent.query.filter_by(kind=pl.EVENT_LEFT).one()
        self.assertIn(f'{len(left):,} channel', gone.detail)

        self.sim.clear(fault)
        self.sync()
        lineup = db.session.get(ProviderLineup, self.lineup_id)
        self.assertEqual(lineup.carried_count, carried)
        self.assertEqual({e.id: e.provider_channel_id for e in self.entries()}, was,
                         'a stream came back as a different channel')
        back = ProviderLineupEvent.query.filter_by(kind=pl.EVENT_CAME_BACK).one()
        self.assertIn(f'{len(left):,} channel', back.detail)

    def test_a_search_reads_the_lineup_and_a_stream_that_leaves_drops_out(self):
        """What a person sees (dev/changelog/2047): before the refresh a search lists every
        stream the subscription has; after it, the streams the playlist lists under the
        playlist's names, the rest behind "Show streams outside the lineups"; and a stream
        the subscription stops listing leaves the search while it is not carried."""
        from app.channel_search import SearchContext, SearchState, search
        from app.channel_search_rows import build_rows
        everything = frozenset({'shownoepg', 'showuntested', 'showmembers'})

        def found(*more):
            state = SearchState(standing=everything | set(more), page_size=500)
            ctx = SearchContext.build()
            return build_rows(search(state, ctx), state, ctx)

        before = found()
        self.refresh()
        after = found()
        # A stream whose own row a hide rule hides (a divider) stays hidden, whatever the
        # playlist calls it.
        visible = {pc for (pc,) in db.session.query(Channel.provider_channel_id)
                   .filter(Channel.hidden.is_(False))}
        named = {pc.id: pc.name for pc in ProviderChannel.query.filter(
            ProviderChannel.named_by_lineup_id == self.lineup_id, ProviderChannel.carried)
            if pc.id in visible}
        self.assertTrue(named)
        self.assertLess(len(after), len(before), 'the playlist lists every stream of the panel')
        self.assertEqual(sorted(r['name'] for r in after), sorted(named.values()))
        self.assertTrue(all(r['stream']['in_lineup'] for r in after))
        with_outside = found('showoutside')
        self.assertEqual(len(with_outside), len(before))
        self.assertEqual(sum(1 for r in with_outside if r['stream']['in_lineup'] is False),
                         len(before) - len(after))

        self.sim.inject('lineup_change', 'harbor-tv', drop=0.3)
        still = {str(r.channel.stream_id) for r in self.sim.view('harbor-tv').rows}
        left = {e.stream_key for e in self.entries() if e.carried and e.stream_key not in still}
        self.assertTrue(left, 'the fault dropped nothing the playlist lists')
        self.sync()
        self.assertEqual(len(found()), len(after), 'one missed sync took a channel off the list')
        for row in Channel.query.filter(Channel.provider_stream_id.in_(left)):
            row.last_seen_at = row.last_seen_at - timedelta(days=30)
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()
        gone = {pc.id for pc in ProviderChannel.query.filter(
            ProviderChannel.stream_key.in_(left), ProviderChannel.carried.is_(False))}
        self.assertEqual(len(found()), len(after) - len(gone))
        marked = [r for r in found('showuncarried')
                  if r['kind'] == 'channel' and not r['stream']['carried']]
        self.assertEqual(len(marked), len(gone))

    def test_a_stream_the_playlist_names_that_the_subscription_never_listed(self):
        """The playlist's lines for streams no panel carries (dev/changelog/2048): each is
        a channel with no account row. A search leaves them out and counts them, lists
        them under the playlist's names when asked, and each has a page of its own that
        offers nothing to open. The day the subscription lists one, it is an ordinary
        row."""
        from app.channel_search import SearchContext, SearchState, search
        from app.channel_search_rows import UNCARRIED_ROW, build_rows
        everything = frozenset({'shownoepg', 'showuntested', 'showmembers'})
        self.refresh()
        bare = ProviderChannel.query.filter(
            ProviderChannel.named_by_lineup_id == self.lineup_id,
            ProviderChannel.lead_channel_id.is_(None)).all()
        self.assertEqual(len(bare), CURATED_UNCARRIED)

        def run(*more):
            state = SearchState(standing=everything | set(more), page_size=500)
            ctx = SearchContext.build()
            result = search(state, ctx)
            return result, build_rows(result, state, ctx)

        result, rows = run()
        self.assertFalse([r for r in rows if r['kind'] == UNCARRIED_ROW])
        self.assertEqual(result.standing_hidden.get('showuncarried'), CURATED_UNCARRIED)
        result, rows = run('showuncarried')
        listed = [r for r in rows if r['kind'] == UNCARRIED_ROW]
        self.assertEqual(sorted(r['id'] for r in listed), sorted(pc.id for pc in bare))
        self.assertEqual(sorted(r['name'] for r in listed), sorted(pc.name for pc in bare))
        self.assertEqual(result.total, len(rows))
        for r in listed:
            self.assertEqual(r['stream']['carriers'], [])
            self.assertTrue(r['stream']['categories'])

        page = self.t.client.get(f'/channels/provider/{bare[0].id}')
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('None of your accounts lists this channel right now', html)
        self.assertNotIn(curated_host(self.world.guide_sites[SITE]), html)

        # The subscription lists the stream: a row of the account now carries it.
        row = Channel.query.filter_by(account_id=self.account.id).first()
        came = Channel(account_id=self.account.id, name='Listed at last',
                       stream_id=int(bare[0].stream_key), stream_url=row.stream_url.rsplit(
                           '/', 1)[0] + f'/{bare[0].stream_key}.ts',
                       provider_stream_id=bare[0].stream_key, last_seen_at=row.last_seen_at)
        came.raw_stream_url = came.stream_url
        db.session.add(came)
        db.session.commit()
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()
        _result, rows = run('showuncarried')
        self.assertEqual(len([r for r in rows if r['kind'] == UNCARRIED_ROW]),
                         CURATED_UNCARRIED - 1)
        self.assertEqual(db.session.get(ProviderChannel, bare[0].id).lead_channel_id, came.id)
        moved = self.t.client.get(f'/channels/provider/{bare[0].id}')
        self.assertEqual(moved.status_code, 302)
        self.assertTrue(moved.headers['Location'].endswith(f'/channels/{came.id}'))


if __name__ == '__main__':
    unittest.main()
