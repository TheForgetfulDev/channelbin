"""The EPG Manager (app/routes/epg_manager.py, dev/changelog/1822).

  - BetterChannelsTests: better_channels() is the better-source finding's own set, and the
    scorecard's channel rows say which channels it counts and which are pinned.
  - ProviderScorecardTests: a provider's accounts are scored once per backend stream, each
    account's own guide as one row.
  - PreviewVerdictTests: a reorder preview leads with its verdict, for every caller.
  - ForceRefreshTests: a per-source Force EPG resync reaches the import, and is never deferred.
  - RefusedCountsTests: the refusal sentences the import writes read back as numbers.
  - RouteTests: the page, the scope APIs, a channel's listings, a shared id's channels and
    the bulk pins.

  python3 -m unittest tests.test_epg_manager
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import admission, db  # noqa: E402
from app.database import (Account, Channel, EPGEntry, EpgAlternateEntry,  # noqa: E402
                          EpgSource, EpgSourceChannel, EpgSourceSubscription, Provider,
                          EpgFinding, EPG_FINDING_NAME_MATCHES, EPG_FINDING_SHARED_ID,
                          EPG_STATUS_REFUSED)
from app.epg_scorecard import (AccountScorecard, ChannelScore, ChannelSource,  # noqa: E402
                               OWN_GUIDE_ROW, RULE_DETAIL, RULE_ORDER, RULE_REACH,
                               Reliability, SourceScore,
                               account_findings, better_channels, provider_scorecard,
                               scorecard_json)
from app.epg_sources import (OrderPreview, VERDICT_BETTER, VERDICT_MIXED,  # noqa: E402
                             VERDICT_WORSE, preview_verdict)
from tests.support import make_test_app, seed  # noqa: E402
from tests.support.guide import override, pc  # noqa: E402

ET = ZoneInfo('America/New_York')


def _cs(sid, horizon=None):
    return ChannelSource(sid, 10, 5, horizon, 5, 0, 0, 0, 0, 0)


def _ch(cid, current, best, why, pinned=False, reach_met=False, sources=(1, 2)):
    return ChannelScore(cid, f'C{cid}', current, best, [], [_cs(s) for s in sources], {},
                        pinned, why, (), reach_met)


class BetterChannelsTests(unittest.TestCase):
    """The page's "Use <source>" pins exactly the channels the finding counts."""

    @staticmethod
    def _score(sid):
        return SourceScore(sid, f'S{sid}', sid, True, 10, 1, 5, 10, 0, 100, 0, 0, 0, 0, 0, 0,
                           0, 0, None, 0, 0, 0, 0,
                           Reliability(0, 0, 0, 0, 0, None, None, None))

    def _card(self):
        return AccountScorecard(1, [self._score(1), self._score(2)], None, [
            _ch(1, 1, 2, RULE_DETAIL),                      # counted
            _ch(2, 1, 2, RULE_DETAIL, pinned=True),         # the user chose
            _ch(3, None, 2, RULE_DETAIL),                   # no guide
            _ch(4, 1, 1, None),                             # already best
            _ch(5, 1, 2, RULE_ORDER),                       # only the order separates them
            _ch(6, 1, 2, RULE_REACH, reach_met=True),       # already continued that far
            _ch(7, 1, 2, RULE_REACH),                       # counted
            _ch(8, 3, 2, RULE_DETAIL),                      # its own source no longer covers it
        ])

    def test_the_set_leaves_out_what_the_finding_leaves_out(self):
        self.assertEqual([c.channel_id for c in better_channels(self._card())], [1, 7])

    def test_the_finding_counts_the_same_set(self):
        card = self._card()
        found = [f for f in account_findings(card, {}, []) if f.kind == 'better_source']
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].count, len(better_channels(card)))

    def test_the_json_names_the_rule_and_the_pin(self):
        rows = {r['channel_id']: r for r in scorecard_json(self._card())['channels']}
        self.assertEqual(rows[1]['better'], RULE_DETAIL)
        self.assertIsNone(rows[5]['better'])
        self.assertTrue(rows[2]['pinned'])
        self.assertFalse(rows[1]['pinned'])


class _AppCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.app.test_client()

    def tearDown(self):
        admission.reset_for_tests()
        self.t.cleanup()


def _dir(source, xml_id, until):
    db.session.add(EpgSourceChannel(source_id=source.id, xml_id=xml_id, entry_count=10,
                                    distinct_titles=5, horizon_until=until))


class ProviderScorecardTests(_AppCase):
    """Two accounts on one provider carry stream s1 both: it is one stream, not two."""

    def setUp(self):
        super().setUp()
        self.prov = Provider(name='Strongish')
        db.session.add(self.prov)
        db.session.flush()
        self.a = seed.make_account(name='A', provider_id=self.prov.id)
        self.b = seed.make_account(name='B', provider_id=self.prov.id)
        self.own_a = seed.make_epg_source(self.a, name='A guide')
        self.own_b = seed.make_epg_source(self.b, name='B guide')
        self.shared = EpgSource(kind='url', owner_provider_id=self.prov.id, name='Shared file',
                                url='http://shared.test/epg.xml')
        db.session.add(self.shared)
        db.session.flush()
        for acc in (self.a, self.b):
            db.session.add(EpgSourceSubscription(source_id=self.shared.id, account_id=acc.id,
                                                 priority=2))
        seed.make_channel(self.a, name='One', epg_channel_id='x1', provider_stream_id='s1')
        seed.make_channel(self.a, name='Two', epg_channel_id='x2', provider_stream_id='s2')
        seed.make_channel(self.b, name='One again', epg_channel_id='x1', provider_stream_id='s1')
        seed.make_channel(self.b, name='Three', epg_channel_id='x3', provider_stream_id='s3')
        far = datetime.utcnow() + timedelta(days=3)
        _dir(self.own_a, 'x1', far)
        _dir(self.own_b, 'x3', far)
        _dir(self.shared, 'x1', far + timedelta(days=2))
        _dir(self.shared, 'x2', far + timedelta(days=2))
        db.session.commit()

    def test_streams_are_counted_once_and_the_own_guides_are_one_row(self):
        card = provider_scorecard(self.prov.id, ET, False)
        self.assertEqual(card.accounts, [self.a.id, self.b.id])
        self.assertEqual(card.streams, 3)
        self.assertEqual(card.by_account, {self.a.id: 2, self.b.id: 2})
        self.assertEqual(card.no_guide, 0)
        rows = {r.key: r for r in card.rows}
        self.assertEqual(card.rows[0].key, OWN_GUIDE_ROW)
        self.assertEqual((rows[OWN_GUIDE_ROW].covered, rows[OWN_GUIDE_ROW].only_here), (2, 1))
        self.assertEqual((rows[str(self.shared.id)].covered, rows[str(self.shared.id)].only_here),
                         (2, 1))
        # Reach counts channels as each account's own scorecard does: three on the shared file.
        self.assertEqual(rows[str(self.shared.id)].reach.channels, 3)

    def test_the_api_answers_with_each_account(self):
        body = self.client.get(f'/api/epg-manager/providers/{self.prov.id}').get_json()
        self.assertTrue(body['success'])
        self.assertEqual(body['scorecard']['streams'], 3)
        self.assertEqual(set(body['accounts']), {str(self.a.id), str(self.b.id)})
        self.assertEqual(self.client.get('/api/epg-manager/providers/999').status_code, 404)


def _preview(**kw):
    base = dict(accounts=1, changes={(1, 2): 3}, same=0, moved=0, different=0, only_before=0,
                only_after=0, described_before=0, described_after=0, episodes_before=0,
                episodes_after=0, unaligned=0, refilled=0, shorter=0, most_hours_shorter=0,
                renamed=0, placeholder_before=0, placeholder_after=0)
    base.update(kw)
    return OrderPreview(**base)


class PreviewVerdictTests(_AppCase):

    def test_more_descriptions_is_better_and_a_lost_guide_is_worse(self):
        word, lines = preview_verdict(_preview(described_before=100, described_after=200))
        self.assertEqual(word, VERDICT_BETTER)
        self.assertEqual(lines[0], 'On the whole: better.')
        self.assertIn('more descriptions (100 to 200)', lines[1])
        word, _lines = preview_verdict(_preview(changes={(1, None): 4}))
        self.assertEqual(word, VERDICT_WORSE)
        word, _lines = preview_verdict(_preview(described_before=100, described_after=200,
                                                shorter=2))
        self.assertEqual(word, VERDICT_MIXED)

    def test_a_small_change_is_about_the_same_and_no_change_has_no_verdict(self):
        word, _lines = preview_verdict(_preview(described_before=1000, described_after=1020))
        self.assertEqual(word, 'about the same')
        self.assertIsNone(preview_verdict(_preview(changes={})))

    def test_most_slots_differing_says_one_side_is_probably_wrong(self):
        _word, lines = preview_verdict(_preview(same=10, different=40))
        self.assertTrue(any(line.startswith('To check:') for line in lines))

    def test_the_preview_route_leads_with_it(self):
        acc = seed.make_account(name='Alpha')
        seed.make_epg_source(acc, name='First')
        second = EpgSource(kind='url', owner_account_id=acc.id, name='Second',
                           url='http://second.test/epg.xml')
        db.session.add(second)
        db.session.flush()
        db.session.add(EpgSourceSubscription(source_id=second.id, account_id=acc.id, priority=2))
        db.session.commit()
        fake = _preview(described_before=0, described_after=50)
        with mock.patch('app.epg_sources.preview_orders', return_value=fake):
            body = self.client.get(f'/api/accounts/{acc.id}/epg-sources/{second.id}/'
                                   'move-preview?direction=up').get_json()
        self.assertEqual(body['verdict'], VERDICT_BETTER)
        self.assertEqual(body['lines'][0], 'On the whole: better.')


class ForceRefreshTests(_AppCase):

    def setUp(self):
        super().setUp()
        self.acc = seed.make_account(name='Alpha')
        self.src = seed.make_epg_source(self.acc, name='File')
        db.session.commit()

    def test_force_reaches_the_import(self):
        from app import accounts as accounts_mod
        seen = {}

        def _refresh(source, *_a, force_epg_resync=False, **_kw):
            seen['force'] = force_epg_resync
            return 0, None

        with mock.patch.object(accounts_mod, 'refresh_source', side_effect=_refresh), \
                mock.patch.object(accounts_mod, 'update_source_stale_alert'):
            ticket = admission.try_start(admission.KIND_SYNC, 'test')
            accounts_mod.refresh_source_standalone(self.t.app, self.src.id, ticket=ticket,
                                                   force_epg_resync=True)
        self.assertTrue(seen['force'])

    def test_the_route_passes_force_and_a_refused_force_is_not_deferred(self):
        from app import accounts as accounts_mod
        with mock.patch.object(accounts_mod.threading.Thread, 'start'):
            body = self.client.post(f'/api/accounts/{self.acc.id}/epg-sources/{self.src.id}/refresh',
                                    json={'force': True}).get_json()
        self.assertTrue(body['refresh_started'])
        self.assertIn('however much smaller', body['message'])
        admission.reset_for_tests()
        ticket = admission.try_start(admission.KIND_SYNC, 'account 9')
        try:
            with mock.patch('app.scheduler.defer_source_refresh') as defer:
                started, message = accounts_mod.start_source_refresh(self.t.app, self.src.id,
                                                                     force=True)
        finally:
            admission.release(ticket)
        self.assertFalse(started)
        self.assertIn('did not start', message)
        defer.assert_not_called()


class RefusedCountsTests(unittest.TestCase):

    def test_each_refusal_sentence_reads_back(self):
        """Fed by the functions that write the sentences, so rewording either fails here."""
        from app.accounts import _empty_feed_reason, _threshold_reason, refused_counts
        threshold = _threshold_reason('provider returned 3123 matching EPG entries', 226611,
                                      20, 45323)
        self.assertEqual(refused_counts(threshold), (3123, 226611))
        none = _threshold_reason('the feed had 9 programs, but none matched the EPG id of a '
                                 'visible channel', 80, 20, 16)
        self.assertEqual(refused_counts(none), (0, 80))
        self.assertEqual(refused_counts(_empty_feed_reason(b'<tv/>', 4, 500)), (0, 500))
        self.assertIsNone(refused_counts('HTTP 404'))
        self.assertIsNone(refused_counts(None))


class RouteTests(_AppCase):

    def setUp(self):
        super().setUp()
        self.acc = seed.make_account(name='Alpha')
        self.first = seed.make_epg_source(self.acc, name='First')
        self.second = EpgSource(kind='url', owner_account_id=self.acc.id, name='Second',
                                url='http://second.test/epg.xml')
        db.session.add(self.second)
        db.session.flush()
        db.session.add(EpgSourceSubscription(source_id=self.second.id, account_id=self.acc.id,
                                             priority=2))
        self.ch = seed.make_channel(self.acc, name='News', epg_channel_id='news')
        self.ch2 = seed.make_channel(self.acc, name='Film', epg_channel_id='film')
        self.other = seed.make_account(name='Beta')
        self.foreign = seed.make_channel(self.other, name='Elsewhere')
        self.idle = seed.make_account(name='Idle')
        db.session.commit()

    def test_the_page_boots_every_account_and_its_order(self):
        r = self.client.get('/epg-manager?account=%d' % self.acc.id)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn('id="em-boot"', html)
        self.assertIn('"name": "Idle"', html)
        self.assertIn(f'"sources": [{self.first.id}, {self.second.id}]', html)
        self.assertIn('js/dropdown.js', html)

    def _boot_accounts(self):
        import json
        import re
        html = self.client.get('/epg-manager').get_data(as_text=True)
        boot = json.loads(re.search(r'<script type="application/json" id="em-boot">(.*?)</script>',
                                    html, re.S).group(1))
        return {a['name']: a for a in boot['accounts']}

    def test_the_list_of_accounts_counts_what_each_to_do_tab_lists(self):
        """The page's list says "N things to do" for an account, so N is what that account's To
        do tab will hold (dev/changelog/2125): each stored finding, the same shared id found in
        two sources as one item, and a source it reads whose last refresh was refused. A number
        the person cannot explain is worse than none."""
        now = datetime.utcnow()
        for sid in (self.first.id, self.second.id):
            db.session.add(EpgFinding(account_id=self.acc.id, source_id=sid,
                                      kind=EPG_FINDING_SHARED_ID, subject='TS', count=2,
                                      found_at=now, detail='{}'))
        db.session.add(EpgFinding(account_id=self.acc.id, source_id=self.second.id,
                                  kind=EPG_FINDING_NAME_MATCHES, count=1, found_at=now,
                                  detail='{}'))
        self.second.last_status = EPG_STATUS_REFUSED
        db.session.commit()
        accounts = self._boot_accounts()
        # One shared id (not two), one name-match finding, one refused source.
        self.assertEqual(accounts['Alpha']['todo'], 3)
        self.assertEqual(accounts['Beta']['todo'], 0)
        self.assertEqual(accounts['Alpha']['color'], self.acc.color)

    def test_the_account_api_carries_the_scorecard_and_the_sources(self):
        body = self.client.get(f'/api/epg-manager/accounts/{self.acc.id}').get_json()
        self.assertTrue(body['success'])
        self.assertEqual([s['id'] for s in body['sources']], [self.first.id, self.second.id])
        self.assertEqual([s['source_id'] for s in body['scorecard']['sources']],
                         [self.first.id, self.second.id])
        self.assertEqual(body['findings'], [])
        self.assertIsNone(body['sources'][0]['refused'])
        self.assertEqual(self.client.get('/api/epg-manager/accounts/999').status_code, 404)

    def test_a_refused_refresh_is_said_in_numbers(self):
        self.second.last_status = EPG_STATUS_REFUSED
        self.second.last_error = ('import refused: provider returned 12 matching EPG entries; '
                                  'previous sync had 900 - below the 20% collapse threshold.')
        db.session.commit()
        body = self.client.get(f'/api/epg-manager/accounts/{self.acc.id}').get_json()
        refused = {s['id']: s['refused'] for s in body['sources']}
        self.assertEqual(refused[self.second.id], {'got': 12, 'had': 900})
        self.assertIsNone(refused[self.first.id])

    def test_a_channels_listings_come_from_both_tables(self):
        now = datetime.utcnow()
        db.session.add(EPGEntry(provider_channel_id=pc(self.ch), source_id=self.first.id, title='Live one',
                                start_time=now + timedelta(hours=1),
                                stop_time=now + timedelta(hours=2)))
        db.session.add(EpgAlternateEntry(provider_channel_id=pc(self.ch), source_id=self.second.id,
                                         title='Kept one', start_time=now + timedelta(hours=1),
                                         stop_time=now + timedelta(hours=2)))
        db.session.add(EPGEntry(provider_channel_id=pc(self.ch), source_id=self.first.id, title='Too late',
                                start_time=now + timedelta(hours=40),
                                stop_time=now + timedelta(hours=41)))
        db.session.commit()
        body = self.client.get(f'/api/epg-manager/channels/{self.ch.id}/listings').get_json()
        first = body['listings'][str(self.first.id)]
        second = body['listings'][str(self.second.id)]
        self.assertEqual([x[2] for x in first], ['Live one'])
        self.assertTrue(first[0][5])
        self.assertEqual([x[2] for x in second], ['Kept one'])
        self.assertFalse(second[0][5])

    def test_pins_set_and_clear_through_the_one_writer(self):
        url = f'/api/epg-manager/accounts/{self.acc.id}/pins'
        with mock.patch('app.epg_scorecard.recheck_soon') as recheck:
            body = self.client.post(url, json={'channel_ids': [self.ch.id, self.ch2.id,
                                                               self.foreign.id, 99999],
                                               'source_id': self.second.id}).get_json()
        self.assertEqual(body['changed'], 2, body)
        self.assertEqual(body['skipped'], 2)
        # Which were left alone, and why (DESIGN-epg-sources.md §16).
        self.assertEqual(sorted((s['id'], s['reason']) for s in body['skipped_ids']),
                         [(self.foreign.id, 'other_account'), (99999, 'not_found')])
        self.assertIn('1 not on this account', body['message'])
        recheck.assert_called_once()
        db.session.expire_all()
        self.assertEqual(override(db.session.get(Channel, self.ch.id)), self.second.id)
        self.assertIsNone(override(db.session.get(Channel, self.foreign.id)))
        with mock.patch('app.epg_scorecard.recheck_soon'):
            body = self.client.post(url, json={'channel_ids': [self.ch.id],
                                               'source_id': None}).get_json()
        self.assertEqual(body['changed'], 1)
        db.session.expire_all()
        self.assertIsNone(override(db.session.get(Channel, self.ch.id)))

    def test_pins_refuse_a_source_the_account_does_not_read(self):
        src = seed.make_epg_source(self.other, name='Theirs')
        db.session.commit()
        r = self.client.post(f'/api/epg-manager/accounts/{self.acc.id}/pins',
                             json={'channel_ids': [self.ch.id], 'source_id': src.id})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f'/api/epg-manager/accounts/{self.acc.id}/pins',
                             json={'channel_ids': [], 'source_id': self.second.id})
        self.assertEqual(r.status_code, 400)

    def test_use_better_pins_only_shown_channels_the_finding_still_counts(self):
        """DESIGN-epg-sources.md §16: the ids the user was shown, each checked again."""
        third = seed.make_channel(self.acc, name='Third', epg_channel_id='third')
        db.session.commit()
        both = (self.first.id, self.second.id)
        card = AccountScorecard(self.acc.id, [], None, [
            _ch(self.ch.id, self.first.id, self.second.id, RULE_DETAIL, sources=both),
            _ch(self.ch2.id, self.first.id, self.second.id, RULE_ORDER, sources=both),
            _ch(third.id, self.first.id, self.second.id, RULE_DETAIL, sources=both),
        ])
        with mock.patch('app.epg_scorecard.account_scorecard', return_value=card), \
                mock.patch('app.epg_scorecard.recheck_soon'):
            body = self.client.post(f'/api/epg-manager/accounts/{self.acc.id}/use-better',
                                    json={'source_id': self.second.id,
                                          'channel_ids': [self.ch.id, self.ch2.id]}).get_json()
        self.assertEqual((body['changed'], body['skipped']), (1, 1), body)
        self.assertEqual(body['skipped_ids'], [{'id': self.ch2.id, 'reason': 'not_counted'}])
        db.session.expire_all()
        self.assertEqual(override(db.session.get(Channel, self.ch.id)), self.second.id)
        # Shown but no longer counted: left alone.
        self.assertIsNone(override(db.session.get(Channel, self.ch2.id)))
        # Counted but never shown: never touched.
        self.assertIsNone(override(db.session.get(Channel, third.id)))

    def test_shared_lists_the_channels_an_id_misleads(self):
        from app.epg_sources import SharedId
        entry = mock.Mock(xml_id='TS', display_names=['Radio TS'])
        # What find_shared_ids() hands back: ChannelForMatch rows, whose guide is read from
        # each one's provider channel.
        from app.epg_sources import ChannelForMatch
        members = tuple(ChannelForMatch(c.id, c.name, c.account_id, c.epg_channel_id, None,
                                        c.provider_channel_id) for c in (self.ch, self.ch2))
        fake = [SharedId(self.first.id, self.acc.id, entry, members, members, ())]
        with mock.patch('app.routes.epg_manager.shared_ids', return_value=fake):
            body = self.client.get(f'/api/epg-manager/accounts/{self.acc.id}/shared?xml_id=ts').get_json()
        self.assertEqual([c['name'] for c in body['channels']], ['Film', 'News'])
        self.assertEqual(body['parts'][0]['guide_name'], 'Radio TS')
        self.assertEqual(self.client.get(f'/api/epg-manager/accounts/{self.acc.id}/shared').status_code,
                         400)

    def test_the_account_page_still_draws_its_sources(self):
        r = self.client.get(f'/accounts/{self.acc.id}')
        self.assertEqual(r.status_code, 200)
        self.assertIn('Second', r.get_data(as_text=True))
        self.assertTrue(Account.query.count() >= 3)


class UseBetterDayBasisTests(RouteTests):
    def test_use_better_judges_reach_by_the_local_day_as_the_page_does(self):
        """dev/docs/BUGS.md 2026-12-06 @ 08:38 PM: the route judged reach by the UTC day, so a channel the
        page listed (two sources ending on different local days, one UTC day) was skipped."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        card = AccountScorecard(self.acc.id, [], None, [])
        with mock.patch('app.epg_scorecard.account_scorecard', return_value=card) as asked, \
                mock.patch('app.routes.epg_manager.get_display_tz',
                           return_value=ZoneInfo('America/New_York')):
            self.client.post(f'/api/epg-manager/accounts/{self.acc.id}/use-better',
                             json={'source_id': self.second.id, 'channel_ids': [self.ch.id]})
        day_of = asked.call_args.kwargs.get('day_of')
        self.assertIsNotNone(day_of, 'no day basis handed over: the scorecard falls back to UTC days')
        # 03:00 UTC on the 10th is still the 9th in New York.
        self.assertEqual(day_of(datetime(2026, 12, 10, 3, 0)), '2026-12-09')


if __name__ == '__main__':
    unittest.main()
