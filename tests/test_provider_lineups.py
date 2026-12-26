"""Lineups: a curated channel list owned by a provider (dev/changelog/2046,
DESIGN-provider-lineups.md 3.3, 4, 5, 8).

  - PlacementTests: an entry names a channel by the stream id in its URL inside its owner and
    by nothing else; which lineup names a channel; listed; a stream no subscription lists
    gets a channel that comes back by itself; place() is a function of the rows held.
  - RefreshTests: an entry's identity across refreshes, the collapse guard, repeated lines,
    a failed fetch, what the parser keeps and what it drops.
  - OwnerTests: an account on no provider owns a lineup for itself; a lineup follows its
    account onto a provider; deletes take everything.
  - GuideKeyTests: the lineup's guide id is read first in the lineup's own guide only.
  - AdmissionTests and RouteTests: a refresh asks for the sync ticket; the JSON API.

Runs against a throwaway app - never the live dvr.db. No network.
  python3 -m unittest tests.test_provider_lineups
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import admission, db, duplicate_streams  # noqa: E402
from app import account_links as links  # noqa: E402
from app import epg_sources as es  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from app.accounts import _parse_m3u_as_streams  # noqa: E402
from app.database import (  # noqa: E402
    Alert, Channel, ChannelHideRule, EpgSource, EpgSourceSubscription, Provider,
    ProviderChannel, ProviderLineup,
    ProviderLineupEntry, ProviderLineupEvent, ProviderListingOrder, LINEUP_REFRESH_FAILED,
    LINEUP_REFRESH_OK, LINEUP_REFRESH_REFUSED, LISTING_ORDER_OWN_LISTS)
from tests.support import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.seed import make_epg_source  # noqa: E402
from tests.support.lineups import line  # noqa: E402


class _Case(unittest.TestCase):
    """alpha and bravo are two subscriptions on the provider Northwind; harbor is on
    another provider and solo on none."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.client = self.t.app.test_client()
        self.now = datetime.utcnow()
        self.alpha = seed.make_account(name='northwind-alpha', last_sync_at=self.now)
        self.bravo = seed.make_account(name='northwind-bravo', last_sync_at=self.now)
        self.harbor = seed.make_account(name='harbor-direct', last_sync_at=self.now)
        self.solo = seed.make_account(name='solo', last_sync_at=self.now)
        db.session.commit()
        self.northwind = links.create_provider('Northwind', [self.alpha.id, self.bravo.id])[0]
        self.harbor_p = links.create_provider('Harbor', [self.harbor.id])[0]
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

    def store(self, lineup, lines, **kw):
        result = pl.store_lines(lineup, lines, **kw)
        db.session.commit()
        db.session.expire_all()
        return result

    def entries(self, lineup):
        return (ProviderLineupEntry.query.filter_by(lineup_id=lineup.id)
                .order_by(ProviderLineupEntry.position).all())

    def pc_of(self, ch):
        return db.session.get(ProviderChannel, db.session.get(Channel, ch.id).provider_channel_id)

    def events(self, kind):
        return [e.detail for e in ProviderLineupEvent.query.filter_by(kind=kind)
                .order_by(ProviderLineupEvent.id)]


class PlacementTests(_Case):

    def test_an_entry_names_the_channel_with_its_stream_id(self):
        a, b = self.channel(self.alpha, 10), self.channel(self.bravo, 10)
        self.fold()
        lu = self.lineup()
        result = self.store(lu, [line(10, 'Sports One', 'Sports', logo='http://l.example/1.png')])
        self.assertEqual(result.status, LINEUP_REFRESH_OK)
        pc = self.pc_of(a)
        self.assertEqual(pc.id, self.pc_of(b).id)
        entry = self.entries(lu)[0]
        self.assertEqual((entry.provider_channel_id, entry.carried), (pc.id, True))
        self.assertEqual((pc.listed, pc.name, pc.logo_url, pc.named_by_lineup_id),
                         (True, 'Sports One', 'http://l.example/1.png', lu.id))
        lu = db.session.get(ProviderLineup, lu.id)
        self.assertEqual((lu.entry_count, lu.carried_count, lu.uncarried_count, lu.no_id_count),
                         (1, 1, 0, 0))

    def test_never_by_name_and_never_across_providers(self):
        mine = self.channel(self.alpha, 10, name='Alpha Ten')
        theirs = self.channel(self.harbor, 20, name='Sports One')
        alone = self.channel(self.solo, 20, name='Sports One')
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(20, 'Sports One'), line(11, 'Alpha Ten')])
        for ch in (mine, theirs, alone):
            pc = self.pc_of(ch)
            self.assertFalse(pc.listed, ch.name)
            self.assertIsNone(pc.name, ch.name)
        made = {e.provider_channel_id for e in self.entries(lu)}
        self.assertNotIn(self.pc_of(theirs).id, made)
        self.assertNotIn(self.pc_of(alone).id, made)
        self.assertEqual(db.session.get(ProviderLineup, lu.id).carried_count, 0)

    def test_a_stream_the_file_names_twice_is_one_channel_named_by_its_earliest_line(self):
        a = self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'Sports One', 'Sports'),
                        line(10, 'Sports One (Backup)', 'Sunday Football')])
        entries = self.entries(lu)
        self.assertEqual(len(entries), 2)
        self.assertEqual({e.provider_channel_id for e in entries}, {self.pc_of(a).id})
        self.assertEqual(self.pc_of(a).name, 'Sports One')
        self.assertEqual(db.session.get(ProviderLineup, lu.id).carried_count, 1)

    def test_a_stream_nobody_lists_gets_a_channel_and_works_when_a_sync_lists_it(self):
        self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'Sports One'), line(99, 'Kids Central', 'Kids')])
        kids = self.entries(lu)[1]
        pc = db.session.get(ProviderChannel, kids.provider_channel_id)
        self.assertIsNotNone(pc)
        self.assertEqual((pc.carried, pc.lead_channel_id, pc.name, pc.listed, pc.stream_key),
                         (False, None, 'Kids Central', True, '99'))
        self.assertIs(kids.carried, False)
        self.assertEqual(db.session.get(ProviderLineup, lu.id).uncarried_count, 1)
        kept = pc.id
        self.fold()
        self.assertIsNotNone(db.session.get(ProviderChannel, kept),
                             'a recompute removed a channel a lineup names')

        row = self.channel(self.bravo, 99)
        self.fold()
        self.assertEqual(self.pc_of(row).id, kept, 'the stream came back as a different channel')
        self.assertTrue(db.session.get(ProviderChannel, kept).carried)
        self.assertIs(self.entries(lu)[1].carried, True)
        self.assertEqual(db.session.get(ProviderLineup, lu.id).uncarried_count, 0)
        self.assertEqual(self.events(pl.EVENT_CAME_BACK),
                         ['1 channel from "Curated" is now on your accounts.'])

        db.session.delete(db.session.get(Channel, row.id))
        self.fold()
        pc = db.session.get(ProviderChannel, kept)
        self.assertIsNotNone(pc)
        self.assertFalse(pc.carried)
        self.assertEqual(len(self.events(pl.EVENT_LEFT)), 1)

    def test_a_line_with_no_stream_id_is_counted_and_names_nothing(self):
        self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'Sports One'), line(None, 'Static Feed')])
        entry = self.entries(lu)[1]
        self.assertEqual((entry.provider_channel_id, entry.carried), (None, None))
        self.assertEqual(db.session.get(ProviderLineup, lu.id).no_id_count, 1)

    def test_the_first_lineup_in_the_order_names_and_a_move_changes_it(self):
        a = self.channel(self.alpha, 10)
        b = self.channel(self.alpha, 11)
        self.fold()
        first, second = self.lineup('First'), self.lineup('Second')
        self.store(first, [line(10, 'From First')])
        self.store(second, [line(10, 'From Second'), line(11, 'Only Second')])
        self.assertEqual(self.pc_of(a).name, 'From First')
        self.assertEqual((self.pc_of(b).name, self.pc_of(b).listed), ('Only Second', True))
        rows = (ProviderListingOrder.query.filter_by(provider_id=self.northwind.id)
                .order_by(ProviderListingOrder.position).all())
        self.assertEqual([(r.entry, r.lineup_id) for r in rows],
                         [('lineup', first.id), ('lineup', second.id),
                          (LISTING_ORDER_OWN_LISTS, None)])
        pl.move(self.owner, rows[1].id, pl.MOVE_UP)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.pc_of(a).name, 'From Second')
        self.assertEqual(self.pc_of(a).named_by_lineup_id, second.id)
        with self.assertRaises(ValueError):
            pl.move(self.owner, rows[1].id, pl.MOVE_UP)

    def test_a_lineup_turned_off_names_and_lists_nothing_and_keeps_its_lines(self):
        a = self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'Sports One')])
        pl.set_enabled(db.session.get(ProviderLineup, lu.id), False)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual((self.pc_of(a).listed, self.pc_of(a).name), (False, None))
        self.assertEqual(len(self.entries(lu)), 1)
        pl.set_enabled(db.session.get(ProviderLineup, lu.id), True)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual((self.pc_of(a).listed, self.pc_of(a).name), (True, 'Sports One'))

    def test_a_hidden_entry_names_nothing_but_its_channel_is_still_listed(self):
        a = self.channel(self.alpha, 10)
        self.fold()
        db.session.add(ChannelHideRule(target='name_glob', pattern='#####*', enabled=True))
        db.session.commit()
        lu = self.lineup()
        self.store(lu, [line(10, '##### SPORTS #####'), line(10, 'Sports One')])
        divider, real = self.entries(lu)
        self.assertEqual((divider.hidden, divider.hidden_reason), (True, 'name_glob'))
        self.assertFalse(real.hidden)
        self.assertEqual(self.pc_of(a).name, 'Sports One')
        self.store(lu, [line(10, '##### SPORTS #####')])
        self.assertEqual((self.pc_of(a).listed, self.pc_of(a).name), (True, None))
        pl.set_entry_hidden_override(self.entries(lu)[0], False)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual(self.pc_of(a).name, '##### SPORTS #####')

    def test_a_hide_rule_for_one_account_does_not_reach_a_providers_lineup(self):
        self.channel(self.alpha, 10)
        self.fold()
        db.session.add(ChannelHideRule(target='name_glob', pattern='Sports*', enabled=True,
                                       account_id=self.alpha.id))
        db.session.commit()
        lu = self.lineup()
        self.store(lu, [line(10, 'Sports One')])
        self.assertFalse(self.entries(lu)[0].hidden)

    def test_place_run_twice_writes_nothing_the_second_time(self):
        self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'Sports One'), line(99, 'Kids'), line(None, 'Static')])
        before = ProviderLineupEvent.query.count()
        again = pl.place(self.owner)
        db.session.commit()
        self.assertEqual((again['moved'], again['made'], again['channels'], again['refolded']),
                         (0, 0, 0, False))
        self.assertEqual(ProviderLineupEvent.query.count(), before)


class RefreshTests(_Case):

    def setUp(self):
        super().setUp()
        self.channel(self.alpha, 10)
        self.channel(self.alpha, 11)
        self.fold()
        self.lu = self.lineup()

    def test_a_line_with_the_files_own_id_keeps_its_entry_when_it_is_renamed(self):
        self.store(self.lu, [line(10, 'Old Name', file_id='7')])
        entry = self.entries(self.lu)[0]
        pl.set_entry_hidden_override(entry, True)
        db.session.commit()
        self.store(self.lu, [line(10, 'New Name', 'Other', file_id='7')])
        after = self.entries(self.lu)[0]
        self.assertEqual((after.id, after.name, after.category, after.hidden_override),
                         (entry.id, 'New Name', 'Other', True))
        self.assertEqual(self.events(pl.EVENT_OVERRIDE_LOST), [])

    def test_without_one_a_renamed_line_is_a_new_entry_and_a_lost_answer_is_named(self):
        self.store(self.lu, [line(10, 'Old Name'), line(11, 'Stays')])
        old = self.entries(self.lu)[0]
        old_id = old.id
        pl.set_entry_hidden_override(old, True)
        db.session.commit()
        self.store(self.lu, [line(10, 'New Name'), line(11, 'Stays')])
        names = {e.name: e for e in self.entries(self.lu)}
        self.assertEqual(set(names), {'New Name', 'Stays'})
        self.assertNotEqual(names['New Name'].id, old_id)
        self.assertIsNone(names['New Name'].hidden_override)
        lost = self.events(pl.EVENT_OVERRIDE_LOST)
        self.assertEqual(len(lost), 1)
        self.assertIn('"Old Name"', lost[0])

    def test_lines_that_repeat_exactly_stay_one_entry_each(self):
        same = [line(10, 'Placeholder', 'Events') for _ in range(4)]
        self.store(self.lu, same)
        ids = [e.id for e in self.entries(self.lu)]
        self.assertEqual(len(ids), 4)
        self.store(self.lu, same)
        self.assertEqual([e.id for e in self.entries(self.lu)], ids)

    def test_an_empty_or_collapsed_file_is_refused_and_the_entries_kept(self):
        full = [line(10 + i, f'Channel {i}') for i in range(10)]
        self.store(self.lu, full)
        for lines in ([], full[:4]):
            result = self.store(self.lu, lines)
            self.assertEqual(result.status, LINEUP_REFRESH_REFUSED)
            self.assertEqual(len(self.entries(self.lu)), 10)
            lu = db.session.get(ProviderLineup, self.lu.id)
            self.assertEqual(lu.last_status, LINEUP_REFRESH_REFUSED)
            self.assertIn('still in use', lu.last_error)
        self.assertEqual(self.store(self.lu, full[:5]).status, LINEUP_REFRESH_OK)
        self.assertEqual(self.store(self.lu, full[:1], force=True).status, LINEUP_REFRESH_OK)
        self.assertEqual(len(self.entries(self.lu)), 1)

    def test_a_fetch_nothing_answers_is_said_in_plain_words(self):
        """dev/docs/BUGS.md 2026-12-21 (lineup refresh wording): the Jobs tab, the lineup's
        badge and its alert showed "ConnectionError: HTTPSConnectionPool(host=..." as the
        reason. A real fetch against a loopback port nothing listens on."""
        self.store(self.lu, [line(10, 'Sports One')])
        lu = db.session.get(ProviderLineup, self.lu.id)
        lu.url = 'http://127.0.0.1:9/lists/secret-token'
        db.session.commit()
        with self.assertLogs('app.provider_lineups', level='WARNING') as logs:
            result = pl.refresh(self.lu.id)
        db.session.expire_all()
        lu = db.session.get(ProviderLineup, self.lu.id)
        self.assertEqual(result.status, LINEUP_REFRESH_FAILED)
        self.assertEqual(lu.last_error, '127.0.0.1 refused the connection.')
        self.assertIn('ConnectionError', '\n'.join(logs.output), 'the log keeps the raw text')
        self.assertNotIn('secret-token', '\n'.join(logs.output))

    def test_each_kind_of_failed_download_has_its_own_sentence(self):
        import requests
        from app.url_utils import fetch_failure_sentence as say
        url = 'https://lists.example/Curated/secret-token'
        gone = requests.Response()
        gone.status_code = 404
        broken = requests.Response()
        broken.status_code = 502
        ex = requests.exceptions
        cases = [
            (ex.ConnectTimeout('x'), 'lists.example did not answer in time.'),
            (ex.ReadTimeout('x'), 'lists.example took too long to send the file.'),
            (ex.ConnectionError('Max retries exceeded (Caused by NameResolutionError(...))'),
             'The address of lists.example could not be found. Check the address, or the DNS '
             'this machine uses.'),
            (ex.ConnectionError('[Errno 111] Connection refused'),
             'lists.example refused the connection.'),
            (ex.ConnectionError('Max retries exceeded'), 'Could not connect to lists.example.'),
            (ex.SSLError('bad cert'), 'The secure connection to lists.example could not be set up '
                                      '(its certificate was not accepted).'),
            (ex.HTTPError('404', response=gone), 'lists.example says the file is not there (HTTP 404).'),
            (ex.HTTPError('502', response=broken), 'lists.example had an error of its own (HTTP 502).'),
            (ex.TooManyRedirects('x'), 'lists.example kept redirecting and never sent the file.'),
            # dev/docs/BUGS.md 2026-12-23 09:34: both connected, so neither is "could not connect".
            (ex.ConnectionError("HTTPConnectionPool(host='lists.example', port=80): Read timed out."),
             'lists.example stopped sending and the download timed out.'),
            (ex.ConnectionError('[Errno 110] Connection timed out'),
             'Could not connect to lists.example.'),
            (ex.ChunkedEncodingError("('Connection broken: InvalidChunkLength(got length b\'\', 0 "
                                     "bytes read)',)"),
             'The download from lists.example was cut off before it finished.'),
            (ex.ContentDecodingError('bad gzip'), 'lists.example sent a file that could not be unpacked.'),
            (ValueError(f'{url} is odd'), 'https://lists.example/*** is odd.'),
        ]
        for exc, want in cases:
            self.assertEqual(say(exc, url), want, type(exc).__name__)
        self.assertEqual(say(ex.ConnectionError('down')), 'Could not connect to the server.')

    def test_a_failed_fetch_keeps_the_entries_says_why_and_alerts_until_a_good_one(self):
        self.store(self.lu, [line(10, 'Sports One')])
        url = db.session.get(ProviderLineup, self.lu.id).url
        with mock.patch.object(pl, 'fetch_lines',
                               side_effect=ConnectionError(f'could not reach {url}')):
            result = pl.refresh(self.lu.id)
        db.session.expire_all()
        self.assertEqual(result.status, LINEUP_REFRESH_FAILED)
        lu = db.session.get(ProviderLineup, self.lu.id)
        self.assertEqual(lu.last_status, LINEUP_REFRESH_FAILED)
        self.assertNotIn('secret-token', lu.last_error)
        self.assertEqual(len(self.entries(self.lu)), 1)
        standing = Alert.query.filter_by(alert_type=pl.ALERT_REFRESH_FAILED,
                                         dismissed_at=None).all()
        self.assertEqual(len(standing), 1)
        self.assertNotIn('secret-token', standing[0].body)
        self.assertEqual(len(self.events(pl.EVENT_REFRESH_FAILED)), 1)

        with mock.patch.object(pl, 'fetch_lines', return_value=[line(10, 'Sports One')]):
            self.assertEqual(pl.refresh(self.lu.id).status, LINEUP_REFRESH_OK)
        db.session.expire_all()
        self.assertEqual(Alert.query.filter_by(alert_type=pl.ALERT_REFRESH_FAILED,
                                               dismissed_at=None).count(), 0)

    def test_the_parser_keeps_every_tag_and_nothing_of_the_files_host_or_login(self):
        text = ('#EXTM3U\n'
                '#EXTINF:-1 tvg-id="sports.one" tvg-name="Sports One" tvg-logo="http://l/1.png" '
                'group-title="Sports" CUID="41" tvg-chno="7" x-league="PFL",Sports One\n'
                'http://dead-host.example/listuser/listpass/4471\n'
                '#EXTINF:-1 tvg-name="Static",Static\n'
                'http://dead-host.example/feeds/static.ts\n')
        lines = pl.parse_lines(_parse_m3u_as_streams(text))
        self.assertEqual(lines[0], {
            'file_id': '41', 'stream_key': '4471', 'name': 'Sports One', 'category': 'Sports',
            'logo_url': 'http://l/1.png', 'guide_id': 'sports.one',
            'tags': json.dumps({'tvg-chno': '7', 'x-league': 'PFL'}, sort_keys=True)})
        self.assertIsNone(lines[1]['stream_key'])
        self.store(self.lu, lines)
        for entry in self.entries(self.lu):
            stored = ' '.join(str(v) for v in vars(entry).values())
            for secret in ('dead-host', 'listuser', 'listpass'):
                self.assertNotIn(secret, stored)

    def test_a_guide_id_that_changes_is_said_when_the_lineup_names_a_guide(self):
        source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        source.owner_account_id, source.owner_provider_id = None, self.northwind.id
        db.session.commit()
        pl.edit(db.session.get(ProviderLineup, self.lu.id), epg_source_id=source.id)
        db.session.commit()
        self.store(self.lu, [line(10, 'Sports One', file_id='1', guide_id='old.id')])
        self.store(self.lu, [line(10, 'Sports One', file_id='1', guide_id='new.id')])
        self.assertEqual(len(self.events(pl.EVENT_GUIDE_IDS)), 1)


class OwnerTests(_Case):

    def test_an_account_on_no_provider_owns_a_lineup_for_its_own_channels(self):
        mine = self.channel(self.solo, 10)
        other = self.channel(self.alpha, 10)
        self.fold()
        owner = pl.account_owner(self.solo.id)
        lu = self.lineup(owner=owner)
        self.store(lu, [line(10, 'Solo Ten'), line(99, 'Nobody')])
        self.assertEqual(self.pc_of(mine).name, 'Solo Ten')
        self.assertIsNone(self.pc_of(other).name)
        nobody = self.entries(lu)[1]
        self.assertEqual((nobody.provider_channel_id, nobody.carried), (None, False))
        self.assertEqual(db.session.get(ProviderLineup, lu.id).uncarried_count, 1)
        self.assertEqual(pl.switches(owner), {pl.SWITCH_SHOW_OUTSIDE: False})

    def test_an_account_on_a_provider_cannot_own_one(self):
        with self.assertRaises(ValueError) as ctx:
            pl.add(pl.account_owner(self.alpha.id), 'Mine', 'https://lists.example/x')
        self.assertIn('Northwind', str(ctx.exception))

    def test_a_lineup_follows_its_account_onto_a_provider(self):
        mine = self.channel(self.solo, 10)
        self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup(owner=pl.account_owner(self.solo.id))
        self.store(lu, [line(10, 'Solo Ten')])
        links.set_account_provider(self.solo.id, self.northwind.id)
        db.session.expire_all()
        lu = db.session.get(ProviderLineup, lu.id)
        self.assertEqual(pl.owner_of(lu), self.owner)
        self.assertEqual(self.pc_of(mine).name, 'Solo Ten')
        self.assertEqual(ProviderListingOrder.query.filter_by(account_id=self.solo.id).count(), 0)
        self.assertEqual(len(self.events(pl.EVENT_HANDED_OVER)), 1)

    def test_deleting_a_lineup_gives_its_channels_back_and_drops_what_only_it_named(self):
        a = self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'Sports One'), line(99, 'Kids')])
        ghost = self.entries(lu)[1].provider_channel_id
        pl.delete_lineup(db.session.get(ProviderLineup, lu.id))
        db.session.commit()
        self.fold()
        self.assertEqual((self.pc_of(a).listed, self.pc_of(a).name), (False, None))
        self.assertEqual(ProviderLineupEntry.query.count(), 0)
        self.assertEqual(ProviderListingOrder.query.count(), 0)
        self.assertIsNone(db.session.get(ProviderChannel, ghost))

    def test_a_deleted_lineups_activity_goes_with_it_and_no_other_lineups(self):
        """dev/docs/BUGS.md 2026-12-25 (left by a deleted lineup): nothing can show these
        rows once the lineup is gone."""
        self.channel(self.alpha, 10)
        self.fold()
        gone, kept = self.lineup(), self.lineup(name='Kept')
        self.store(gone, [line(10, 'Sports One')])
        gone_id, kept_id = gone.id, kept.id
        with self.assertLogs('app.provider_lineups', level='INFO') as logs:
            pl.delete_lineup(db.session.get(ProviderLineup, gone_id))
        db.session.commit()
        self.assertEqual({e.lineup_id for e in ProviderLineupEvent.query}, {kept_id})
        self.assertIn('lineup "Curated" deleted', '\n'.join(logs.output))

    def test_an_alert_raised_as_the_delete_commits_is_cleared(self):
        self.channel(self.alpha, 10)
        self.fold()
        lineup_id = self.lineup().id
        lu = db.session.get(ProviderLineup, lineup_id)
        lu.last_status, lu.last_error = LINEUP_REFRESH_FAILED, 'It did not answer.'
        db.session.commit()
        from app import accounts
        real = accounts._raise_or_resolve_standing_alert

        def deleted_first(*args, **kw):
            if kw['active']:
                pl.delete_lineup(db.session.get(ProviderLineup, lineup_id))
                db.session.commit()
                pl.forget_jobs([lineup_id])
            return real(*args, **kw)

        with mock.patch.object(accounts, '_raise_or_resolve_standing_alert', deleted_first):
            pl._update_alert(lineup_id)
        self.assertEqual(Alert.query.filter_by(alert_type=pl.ALERT_REFRESH_FAILED).count(), 1)
        self.assertEqual(Alert.query.filter_by(alert_type=pl.ALERT_REFRESH_FAILED,
                                               dismissed_at=None).count(), 0)

    def _guide(self, **owner):
        source = EpgSource(kind='url', name='List guide', url='http://guide.test/x.xml',
                           refresh_interval_hours=24, **owner)
        db.session.add(source)
        db.session.commit()
        return source.id

    def _listed(self, source_id, xml_id):
        """The guide's directory and one program for `xml_id`."""
        from app.accounts import import_source
        start = self.now.strftime('%Y%m%d%H0000 +0000')
        stop = (self.now + timedelta(hours=2)).strftime('%Y%m%d%H0000 +0000')
        import_source(db.session.get(EpgSource, source_id),
                      (f'<tv><channel id="{xml_id}"><display-name>x</display-name></channel>'
                       f'<programme start="{start}" stop="{stop}" channel="{xml_id}">'
                       f'<title>News</title></programme></tv>').encode(), epg_days=3, cfg={})

    def test_giving_its_guide_to_one_account_takes_it_off_the_lineup_and_says_so(self):
        """dev/docs/BUGS.md 2026-12-25 (lineup guide its owner does not own)."""
        a = self.channel(self.alpha, 10)
        self.channel(self.bravo, 20)
        self.fold()
        guide = self._guide(owner_provider_id=self.northwind.id)
        for account in (self.alpha, self.bravo):
            db.session.add(EpgSourceSubscription(source_id=guide, account_id=account.id, priority=9))
        db.session.commit()
        lu = self.lineup(epg_source_id=guide)
        self.store(lu, [dict(line(10, 'Sports One'), guide_id='sports.one'), line(20, 'Kids')])
        self._listed(guide, 'sports.one')
        db.session.expire_all()
        self.assertEqual(self.pc_of(a).epg_source_id, guide)
        resp = self.client.post(
            f'/api/providers/{self.northwind.id}/epg-sources/{guide}/give',
            json={'account_id': self.alpha.id})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertIn('Lineup "Curated" used it as its guide', resp.get_json()['message'])
        db.session.expire_all()
        self.assertIsNone(db.session.get(ProviderLineup, lu.id).epg_source_id)
        said = self.events(pl.EVENT_EDITED)
        self.assertEqual(len(said), 1, said)
        self.assertIn('"List guide", belongs to northwind-alpha', said[0])
        self.assertIsNone(self.pc_of(a).epg_source_id,
                          'it still shows a guide only the lineup said was its own')
        self.assertFalse(ProviderChannel.query.filter_by(guide_resolve_owed=True).count())
        self.assertEqual(self.entries(lu)[0].guide_id, 'sports.one')

    def test_a_lineup_that_follows_its_account_onto_a_provider_leaves_the_accounts_guide(self):
        self.channel(self.solo, 10)
        self.fold()
        guide = self._guide(owner_account_id=self.solo.id)
        lu = self.lineup(owner=pl.account_owner(self.solo.id), epg_source_id=guide)
        self.store(lu, [line(10, 'Solo Ten')])
        links.set_account_provider(self.solo.id, self.northwind.id)
        db.session.expire_all()
        lu = db.session.get(ProviderLineup, lu.id)
        self.assertEqual(pl.owner_of(lu), self.owner)
        self.assertIsNone(lu.epg_source_id)
        self.assertEqual(db.session.get(EpgSource, guide).owner_account_id, self.solo.id)
        self.assertIn('belongs to solo', self.events(pl.EVENT_EDITED)[-1])

    def test_deleting_the_provider_takes_its_lineups_and_names_them(self):
        a = self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'Sports One')])
        preview = self.client.get(f'/api/providers/{self.northwind.id}/delete-preview').get_json()
        self.assertEqual(preview['lineups'], ['Curated'])
        resp = self.client.delete(f'/api/providers/{self.northwind.id}', json={})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertIn('"Curated"', resp.get_json()['message'])
        db.session.expire_all()
        self.assertIsNone(db.session.get(Provider, self.northwind.id))
        self.assertEqual(ProviderLineup.query.count(), 0)
        self.assertEqual(ProviderLineupEntry.query.count(), 0)
        self.assertEqual(ProviderListingOrder.query.count(), 0)
        self.assertEqual((self.pc_of(a).listed, self.pc_of(a).name), (False, None))

    def test_a_failing_lineups_alert_and_activity_go_with_its_provider(self):
        self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        with mock.patch.object(pl, 'fetch_lines', side_effect=ConnectionError('down')):
            pl.refresh(lu.id)
        self.assertEqual(Alert.query.filter_by(alert_type=pl.ALERT_REFRESH_FAILED,
                                               dismissed_at=None).count(), 1)
        self.assertEqual(self.client.delete(f'/api/providers/{self.northwind.id}',
                                            json={}).status_code, 200)
        db.session.expire_all()
        self.assertEqual(Alert.query.filter_by(alert_type=pl.ALERT_REFRESH_FAILED,
                                               dismissed_at=None).count(), 0)
        self.assertEqual(ProviderLineupEvent.query.count(), 0)

    def test_an_account_delete_leaves_nothing_on_a_channel_another_account_also_plays(self):
        """Two accounts on no provider that play one address are one channel. A lineup of
        one that lists it only through a hidden line leaves it listed and unnamed; the
        delete has to clear that too."""
        mine = self.channel(self.solo, 10)
        other_account = seed.make_account(name='solo-two', last_sync_at=self.now)
        other = self.channel(other_account, 10)
        other.stream_url = mine.stream_url
        other.raw_stream_url = mine.raw_stream_url
        self.fold()
        self.assertEqual(self.pc_of(mine).id, self.pc_of(other).id)
        lu = self.lineup(owner=pl.account_owner(self.solo.id))
        self.store(lu, [line(10, 'Solo Ten')])
        pl.set_entry_hidden_override(self.entries(lu)[0], True)
        db.session.commit()
        db.session.expire_all()
        self.assertEqual((self.pc_of(other).listed, self.pc_of(other).name), (True, None))
        self.assertEqual(self.client.delete(f'/api/accounts/{self.solo.id}').status_code, 200)
        db.session.expire_all()
        self.assertFalse(self.pc_of(other).listed)

    def test_deleting_an_account_takes_the_lineup_it_owns(self):
        self.channel(self.solo, 10)
        self.fold()
        lu = self.lineup(owner=pl.account_owner(self.solo.id))
        self.store(lu, [line(10, 'Solo Ten')])
        resp = self.client.delete(f'/api/accounts/{self.solo.id}')
        self.assertEqual(resp.status_code, 200, resp.get_json())
        db.session.expire_all()
        self.assertEqual(ProviderLineup.query.count(), 0)
        self.assertEqual(ProviderLineupEntry.query.count(), 0)
        self.assertEqual(ProviderListingOrder.query.count(), 0)

    def test_a_deleted_guide_source_is_no_longer_a_lineups_guide(self):
        source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        source.owner_account_id, source.owner_provider_id = None, self.northwind.id
        db.session.commit()
        lu = self.lineup(epg_source_id=source.id)
        es._delete_source_rows([source.id])
        db.session.commit()
        db.session.expire_all()
        self.assertIsNone(db.session.get(ProviderLineup, lu.id).epg_source_id)


class GuideKeyTests(_Case):

    def test_the_lineups_guide_id_is_read_first_in_its_own_guide_and_in_no_other(self):
        a = self.channel(self.alpha, 10)
        a.epg_channel_id = 'provider.id'
        self.fold()
        source = make_epg_source(self.alpha, kind='url', url='http://g.example/x.xml')
        source.owner_account_id, source.owner_provider_id = None, self.northwind.id
        db.session.commit()
        lu = self.lineup(epg_source_id=source.id)
        self.store(lu, [line(10, 'Hidden One', guide_id='hidden.id'),
                        line(10, 'Sports One', guide_id='curator.id'),
                        line(10, 'Sports One (Backup)', 'Other', guide_id='curator.id')])
        pl.set_entry_hidden_override(self.entries(lu)[0], True)
        db.session.commit()
        unit = es.load_unit(self.pc_of(a).id)
        self.assertEqual(unit.lineup_keys, ((source.id, 'curator.id'),))
        subs = {self.alpha.id: [source.id, source.id + 1]}
        self.assertEqual([eid for eid, _aid in es.unit_candidates(unit, source.id, subs)],
                         ['curator.id', 'provider.id'])
        self.assertEqual([eid for eid, _aid in es.unit_candidates(unit, source.id + 1, subs)],
                         ['provider.id'])
        pl.set_enabled(db.session.get(ProviderLineup, lu.id), False)
        db.session.commit()
        self.assertEqual(es.load_unit(self.pc_of(a).id).lineup_keys, ())


class AdmissionTests(_Case):

    def test_a_refresh_waits_behind_a_running_sync_and_says_so(self):
        lu = self.lineup()
        ticket = admission.try_start(admission.KIND_SYNC, 'Sync of northwind-alpha')
        self.addCleanup(admission.release, ticket)
        with mock.patch.object(pl, 'refresh') as refresh:
            started, message = pl.start_refresh(self.t.app, lu.id)
            forced, forced_message = pl.start_refresh(self.t.app, lu.id, force=True)
        self.assertFalse(started)
        self.assertFalse(forced)
        self.assertIn('waits', message)
        self.assertIn('did not start', forced_message)
        refresh.assert_not_called()

    def test_a_refresh_that_stops_after_the_fetch_releases_its_ticket_and_says_so(self):
        """Nobody waits on the background thread, so what stopped it has to be on the
        lineup, in its activity and in its alert."""
        lu = self.lineup()
        with mock.patch.object(pl, 'fetch_lines', return_value=[line(10, 'Sports One')]), \
                mock.patch.object(pl, 'store_lines', side_effect=RuntimeError('boom')), \
                self.assertLogs('app.provider_lineups', level='ERROR'):
            pl.refresh_standalone(self.t.app, lu.id)
        self.assertNotIn(admission.KIND_SYNC, admission.active_kinds())
        db.session.expire_all()
        lu = db.session.get(ProviderLineup, lu.id)
        self.assertEqual(lu.last_status, LINEUP_REFRESH_FAILED)
        self.assertIn('RuntimeError', lu.last_error)
        self.assertEqual(len(self.events(pl.EVENT_REFRESH_FAILED)), 1)
        self.assertEqual(Alert.query.filter_by(alert_type=pl.ALERT_REFRESH_FAILED,
                                               dismissed_at=None).count(), 1)

    def test_a_code_error_in_the_fetch_is_not_read_as_a_failed_download(self):
        lu = self.lineup()
        with mock.patch.object(pl, 'fetch_lines', side_effect=ImportError('renamed')):
            with self.assertRaises(ImportError):
                pl.refresh(lu.id)


class HideRuleTests(_Case):

    def test_a_rule_saved_later_reaches_the_entries_a_lineup_already_holds(self):
        """The hide rules' materializer is what a rule save runs: it hides entries too, and
        the channel an entry named stops being named by it."""
        from app import channel_hiding
        a = self.channel(self.alpha, 10)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, 'ZZDIV SPORTS'), line(10, 'Sports One')])
        self.assertEqual(self.pc_of(a).name, 'ZZDIV SPORTS')
        db.session.add(ChannelHideRule(target='name_glob', pattern='ZZDIV*', enabled=True))
        db.session.commit()
        self.assertTrue(channel_hiding.materialize('test').granted)
        db.session.expire_all()
        self.assertTrue(self.entries(lu)[0].hidden)
        self.assertEqual(self.pc_of(a).name, 'Sports One')


class ScheduleTests(unittest.TestCase):
    """Needs the live scheduler, against the temp jobstore: the assertions are about jobs."""

    def setUp(self):
        from app import scheduler
        self.sched = scheduler
        self.t = make_test_app(start_scheduler=True, csrf=False)
        self.addCleanup(self.t.cleanup)
        account = seed.make_account(name='solo')
        db.session.commit()
        self.lu = pl.add(pl.account_owner(account.id), 'Curated', 'https://lists.example/x',
                         refresh_interval_hours=6)
        db.session.commit()

    def job(self, retry=False):
        name = (self.sched.provider_lineup_retry_job_id if retry
                else self.sched.provider_lineup_job_id)(self.lu.id)
        return self.sched.get_scheduler().get_job(name)

    def test_an_enabled_lineup_has_a_job_and_one_turned_off_or_deleted_has_none(self):
        from datetime import timedelta
        self.sched.schedule_provider_lineup_refresh(self.t.app, self.lu.id)
        self.assertEqual(self.job().trigger.interval, timedelta(hours=6))
        pl.set_enabled(db.session.get(ProviderLineup, self.lu.id), False)
        db.session.commit()
        self.sched.schedule_provider_lineup_refresh(self.t.app, self.lu.id)
        self.assertIsNone(self.job())

        pl.set_enabled(db.session.get(ProviderLineup, self.lu.id), True)
        db.session.commit()
        self.sched.schedule_provider_lineup_refresh(self.t.app, self.lu.id)
        self.sched.defer_provider_lineup_refresh(self.lu.id, 'busy')
        self.assertIsNotNone(self.job())
        self.assertIsNotNone(self.job(retry=True))
        resp = self.t.app.test_client().delete(f'/api/provider-lineups/{self.lu.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self.job())
        self.assertIsNone(self.job(retry=True))

    def test_a_refused_run_queues_a_retry_and_the_jobs_page_names_both(self):
        from app.routes.jobs import _build_job_list
        self.sched.schedule_provider_lineup_refresh(self.t.app, self.lu.id)
        refusal = admission.Refusal(kind=admission.KIND_SYNC, blocked_by=admission.KIND_SYNC,
                                    reason='an account sync is already running')
        with mock.patch.object(pl, 'refresh_standalone', return_value=refusal):
            self.sched._provider_lineup_refresh_job(self.lu.id)
        self.assertTrue(self.job(retry=True).kwargs['retry'])
        with self.t.app.test_request_context():
            names = {j['display_name'] for j in _build_job_list()}
        self.assertIn('Lineup refresh: Curated', names)
        self.assertIn('Lineup refresh retry: Curated', names)


class RouteTests(_Case):

    def setUp(self):
        super().setUp()
        self.channel(self.alpha, 10)
        self.fold()
        patcher = mock.patch.object(pl, 'start_refresh', return_value=(True, 'Refreshing now.'))
        self.start_refresh = patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, **body):
        body = {'name': 'Curated', 'url': 'https://lists.example/path/secret-token', **body}
        return self.client.post(f'/api/providers/{self.northwind.id}/provider-lineups', json=body)

    def test_add_list_edit_refresh_and_delete(self):
        resp = self.add()
        self.assertEqual(resp.status_code, 200, resp.get_json())
        lineup_id = resp.get_json()['lineup_id']
        self.start_refresh.assert_called_once()
        listed = self.client.get(
            f'/api/providers/{self.northwind.id}/provider-lineups').get_json()
        self.assertEqual([row['entry'] for row in listed['order']], ['lineup', 'own_lists'])
        self.assertEqual(listed['order'][0]['lineup']['url'], 'https://lists.example/***')
        self.assertNotIn('secret-token', json.dumps(listed))
        self.assertEqual(listed['switches'], {'show_outside_lineups': False,
                                              'show_uncarried': False})

        one = self.client.get(f'/api/provider-lineups/{lineup_id}').get_json()
        self.assertTrue(one['lineup']['full_url'].endswith('secret-token'))
        self.assertEqual(one['total'], 0)

        saved = self.client.post(f'/api/provider-lineups/{lineup_id}',
                                 json={'name': 'Renamed', 'enabled': False}).get_json()
        self.assertEqual(sorted(saved['changed']), ['enabled', 'name'])
        self.assertEqual(self.start_refresh.call_count, 1, 'a rename fetched the file again')
        self.client.post(f'/api/provider-lineups/{lineup_id}',
                         json={'url': 'https://lists.example/other'})
        self.assertEqual(self.start_refresh.call_count, 2)

        self.assertEqual(self.client.post(f'/api/provider-lineups/{lineup_id}/refresh',
                                          json={'force': True}).status_code, 200)
        self.assertIs(self.start_refresh.call_args.kwargs['force'], True)

        self.assertEqual(self.client.get('/api/provider-lineups/99999').status_code, 404)
        gone = self.client.delete(f'/api/provider-lineups/{lineup_id}')
        self.assertEqual(gone.status_code, 200)
        self.assertEqual(ProviderLineup.query.count(), 0)
        self.assertEqual(self.client.delete(f'/api/provider-lineups/{lineup_id}').status_code, 404)

    def test_what_a_person_typed_wrong_is_answered_in_a_sentence(self):
        for body, word in (({'name': ''}, 'name'), ({'url': 'ftp://x'}, 'http'),
                           ({'refresh_interval_hours': 0}, 'interval'),
                           ({'epg_source_id': 999}, 'EPG source')):
            resp = self.add(**body)
            self.assertEqual(resp.status_code, 400, body)
            self.assertIn(word, resp.get_json()['error'])
        self.assertEqual(self.add().status_code, 200)
        self.assertEqual(self.add().status_code, 400, 'two lineups of one owner share a name')
        self.assertEqual(self.client.post('/api/providers/9999/provider-lineups',
                                          json={}).status_code, 404)
        self.assertEqual(ProviderLineup.query.count(), 1)

    def test_switches_and_the_order_are_changed_through_their_routes(self):
        self.add()
        second = self.add(name='Second').get_json()['lineup_id']
        url = f'/api/providers/{self.northwind.id}/listing-switches'
        on = self.client.post(url, json={'switch': 'show_outside_lineups', 'value': True})
        self.assertEqual(on.get_json()['switches']['show_outside_lineups'], True)
        self.assertEqual(self.client.post(url, json={'switch': 'nope', 'value': True}).status_code,
                         400)
        self.assertEqual(self.client.post(
            f'/api/accounts/{self.solo.id}/listing-switches',
            json={'switch': 'show_uncarried', 'value': True}).status_code, 400)
        self.assertEqual(len(self.events(pl.EVENT_SWITCH)), 1)

        row = ProviderListingOrder.query.filter_by(lineup_id=second).one()
        moved = self.client.post(
            f'/api/providers/{self.northwind.id}/listing-order/{row.id}/move',
            json={'direction': 'up'})
        self.assertEqual(moved.status_code, 200, moved.get_json())
        self.assertEqual(moved.get_json()['order'][0]['lineup']['id'], second)
        self.assertEqual(self.client.post(
            f'/api/providers/{self.northwind.id}/listing-order/{row.id}/move',
            json={'direction': 'up'}).status_code, 400)

    def test_a_lines_one_answer_is_given_through_its_route(self):
        lineup_id = self.add().get_json()['lineup_id']
        pl.store_lines(db.session.get(ProviderLineup, lineup_id), [line(10, 'Sports One')])
        db.session.commit()
        entry = ProviderLineupEntry.query.one()
        url = f'/api/provider-lineups/{lineup_id}/entries/{entry.id}/hidden'
        self.assertEqual(self.client.post(url, json={'value': True}).status_code, 200)
        db.session.expire_all()
        self.assertTrue(db.session.get(ProviderLineupEntry, entry.id).hidden)
        self.assertEqual(self.client.post(url, json={'value': 'yes'}).status_code, 400)
        self.assertEqual(self.client.post(
            f'/api/provider-lineups/{lineup_id}/entries/99999/hidden',
            json={'value': None}).status_code, 404)
        page = self.client.get(f'/api/provider-lineups/{lineup_id}').get_json()
        self.assertEqual(page['entries'][0]['state'], pl.ENTRY_CARRIED)
        self.assertEqual(page['entries'][0]['hidden_reason'], 'manual')


if __name__ == '__main__':
    unittest.main()
