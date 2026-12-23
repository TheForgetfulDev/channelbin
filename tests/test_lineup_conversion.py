"""An account that is really a curated list becomes a lineup (dev/changelog/2053,
DESIGN-provider-lineups.md 9).

  - TestOfAList: which accounts are lists, from stored facts, and which never are.
  - ConvertTests: one conversion end to end: the entries, the members, the usage, the history,
    the guide, the searches, the lists that name the account, the report.
  - PhaseTests: a run cut short is taken up where it stopped; it waits for quiet; it stops
    with an alert and goes on; what may not be touched meanwhile.
  - PromptTests: a change that would make an account a list asks first, and unanswered it
    changes nothing.
  - PageTests: where a conversion is, and its report, on the pages.

The cast: `alpha` is a subscription on the provider Northwind, `curated` a list on it that
streams through alpha's login. Streams 10 and 11 are on both, 12 on the list alone.

Runs against a throwaway app - never the live dvr.db. No network.
  python3 -m unittest tests.test_lineup_conversion
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


from app import account_stats, db, duplicate_streams, migrations  # noqa: E402
from app import account_links as links  # noqa: E402
from app import lineup_conversion as lc  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from app import provider_lineups_view as view  # noqa: E402
from app.database import (  # noqa: E402
    Account, AccountHost, AccountLogin, AccountStatDay, Alert, AutoRule, Channel,
    ChannelGroupMember, ChannelHideRule, ChannelTest, EPGEntry, EpgSource, LineupConversion,
    Login, OutputFeedLogin, ProviderChannel, ProviderLineup, ProviderLineupEntry, Recording,
    RecordingSegment, EPG_SOURCE_URL, HIDE_TARGET_NAME_GLOB, LINEUP_CONVERSION_BY_PERSON, LINEUP_CONVERSION_DELETE,
    LINEUP_CONVERSION_DONE, LINEUP_CONVERSION_GUIDE, LINEUP_CONVERSION_OFF,
    LINEUP_CONVERSION_REPORT, LINEUP_CONVERSION_USAGE, LINEUP_CONVERSION_WAITING)
from tests.support import make_test_app, seed  # noqa: E402
from tests.support.lineups import line  # noqa: E402
from tests.support.output_feed import add_login as add_feed_login  # noqa: E402


class _Case(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.client = self.t.app.test_client()
        self.now = datetime.utcnow()
        self.alpha = seed.make_account(name='northwind-alpha', last_sync_at=self.now)
        self.curated = seed.make_account(name='northwind-curated', last_sync_at=self.now)
        self.curated.m3u_url = 'https://lists.example/nw/secret'
        self.harbor = seed.make_account(name='harbor-direct', last_sync_at=self.now)
        db.session.commit()
        self.northwind = links.create_provider('Northwind', [self.alpha.id, self.curated.id])[0]
        self.login = self.make_login(self.alpha, 'alpha-login', playlist=True)
        self.own = self.make_login(self.curated, 'list-login', playlist=True)
        db.session.commit()

    def make_login(self, account, name, playlist=False):
        login = Login(name=name, username=name, password='pw', max_connections=1,
                      playlist_account_id=account.id if playlist else None,
                      home_account_id=account.id, created_at=self.now, updated_at=self.now)
        db.session.add(login)
        db.session.flush()
        db.session.add(AccountLogin(account_id=account.id, login_id=login.id, position=0))
        return login

    def hold(self, account, login, enabled=True):
        row = AccountLogin.query.filter_by(account_id=account.id, login_id=login.id).first()
        if row is None:
            row = AccountLogin(account_id=account.id, login_id=login.id, position=1)
            db.session.add(row)
        row.enabled = enabled
        db.session.commit()

    def host(self, account, on):
        db.session.add(AccountHost(account_id=account.id, host='file.example', position=0,
                                   from_playlist=True, enabled=on))
        db.session.commit()

    def make_it_a_list(self):
        self.hold(self.curated, self.login)
        self.hold(self.curated, self.own, enabled=False)

    def is_list(self, account=None):
        db.session.expire_all()
        return lc.is_list(lc.facts_for((account or self.curated).id))

    def channel(self, account, sid, **kw):
        ch = seed.make_channel(account, name=kw.pop('name', f'{account.name} {sid}'),
                               last_seen_at=self.now, provider_channel=False, **kw)
        ch.stream_url = ch.raw_stream_url = f'http://{account.name}.example/live/u/p/{sid}.ts'
        ch.provider_stream_id = str(sid)
        return ch

    def fold(self):
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()

    def streams(self):
        """10 and 11 on both, 12 on the list alone, 13 on alpha alone."""
        self.a10, self.a11 = self.channel(self.alpha, 10), self.channel(self.alpha, 11)
        self.channel(self.alpha, 13)
        for ch in (self.a10, self.a11):
            ch.category_name = 'US| SPORTS'
        self.c10 = self.channel(self.curated, 10, name='Sports One', category_name='Sports',
                                provider_position=0)
        self.c11 = self.channel(self.curated, 11, name='Sports Two', category_name='Sports',
                                provider_position=1)
        self.c12 = self.channel(self.curated, 12, name='Rare', category_name='Rare',
                                provider_position=2)
        self.fold()
        self.ids = {n: getattr(self, n).id for n in ('a10', 'a11', 'c10', 'c11', 'c12')}
        self.pc = {n: db.session.get(Channel, i).provider_channel_id for n, i in self.ids.items()}

    def convert(self):
        self.cid = self.curated.id
        lc.start(self.cid)
        self.run_it()
        self.assertEqual(self.conv().phase, LINEUP_CONVERSION_DONE, self.conv().last_error)
        return ProviderLineup.query.one()

    def run_it(self):
        lc.run_pending(self.t.app)
        db.session.expire_all()

    def conv(self):
        db.session.expire_all()
        return LineupConversion.query.one()

    def lines(self):
        return [x['text'] for x in json.loads(self.conv().report)['lines']]


class TestOfAList(_Case):

    def test_its_own_login_off_and_another_accounts_on(self):
        self.assertFalse(self.is_list())
        self.make_it_a_list()
        self.assertTrue(self.is_list())

    def test_a_file_carrying_the_subscriptions_login_is_told_by_its_host(self):
        """A curator's service that writes the buyer's own credentials into the list: the
        login the file carries is the subscription's own row, and only the host is off."""
        AccountLogin.query.filter_by(account_id=self.curated.id).delete()
        self.hold(self.curated, self.login)
        self.assertFalse(self.is_list())
        self.host(self.curated, on=False)
        self.assertTrue(self.is_list())

    def test_the_host_still_on_is_no_list(self):
        AccountLogin.query.filter_by(account_id=self.curated.id).delete()
        self.hold(self.curated, self.login)
        self.host(self.curated, on=True)
        self.assertFalse(self.is_list())

    def test_a_subscription_sharing_logins_both_ways_is_none(self):
        """Two real subscriptions that each stream on the other's login keep their own on."""
        self.hold(self.curated, self.login)
        self.hold(self.alpha, self.own)
        self.assertFalse(self.is_list())
        self.assertFalse(self.is_list(self.alpha))

    def test_its_own_second_login_on_is_none(self):
        self.make_it_a_list()
        self.make_login(self.curated, 'spare')
        db.session.commit()
        self.assertFalse(self.is_list())

    def test_nothing_on_is_none(self):
        self.make_it_a_list()
        self.hold(self.curated, self.login, enabled=False)
        self.assertFalse(self.is_list())

    def test_an_xtream_account_and_one_alone_are_none(self):
        self.make_it_a_list()
        facts = lc.facts_for(self.curated.id)
        self.assertTrue(lc.is_list(facts))
        self.assertFalse(lc.is_list(facts._replace(account_type='xtream')))
        self.assertFalse(lc.is_list(facts._replace(others=False)))
        self.assertFalse(lc.is_list(facts._replace(provider_id=None)))
        self.assertFalse(lc.is_list(facts._replace(url='/config/list.m3u')))

    def test_the_upgrade_registers_each_list_once(self):
        self.make_it_a_list()
        db.session.execute(db.text(migrations._BACKFILL_LEDGER_DDL))
        db.session.execute(db.text(
            'INSERT INTO migration_backfills (name, registered_at) VALUES (:n, :t)'),
            {'n': migrations._BF_LIST_ACCOUNTS, 't': str(self.now)})
        db.session.commit()
        self.assertTrue(migrations.obligation_pending(migrations._BF_LIST_ACCOUNTS))
        with self.assertLogs('app.lineup_conversion', 'WARNING'):
            lc.find_at_upgrade()
        conv = self.conv()
        self.assertEqual((conv.account_id, conv.phase), (self.curated.id, LINEUP_CONVERSION_WAITING))
        self.assertFalse(migrations.obligation_pending(migrations._BF_LIST_ACCOUNTS))
        db.session.delete(conv)
        db.session.commit()
        lc.find_at_upgrade()
        self.assertEqual(LineupConversion.query.count(), 0)


class ConvertTests(_Case):

    def setUp(self):
        super().setUp()
        self.streams()
        self.make_it_a_list()

    def test_the_rows_become_the_entries_and_the_account_goes(self):
        self.c11.hidden_override = True
        db.session.commit()
        lu = self.convert()
        self.assertIsNone(db.session.get(Account, self.cid))
        self.assertEqual((lu.name, lu.owner_provider_id, lu.url, lu.enabled),
                         ('northwind-curated', self.northwind.id, 'https://lists.example/nw/secret', True))
        rows = ProviderLineupEntry.query.order_by(ProviderLineupEntry.position).all()
        self.assertEqual([(e.stream_key, e.name, e.category, e.provider_channel_id, e.carried,
                           e.hidden_override) for e in rows],
                         [('10', 'Sports One', 'Sports', self.pc['a10'], True, None),
                          ('11', 'Sports Two', 'Sports', self.pc['a11'], True, True),
                          ('12', 'Rare', 'Rare', self.pc['c12'], False, None)])
        pc = db.session.get(ProviderChannel, self.pc['a10'])
        self.assertEqual((pc.name, pc.listed, pc.carried), ('Sports One', True, True))
        self.assertFalse(db.session.get(ProviderChannel, self.pc['c12']).carried)
        self.assertIsNotNone(db.session.get(Account, self.alpha.id))
        self.assertEqual([r.login_id for r in AccountLogin.query.filter_by(account_id=self.alpha.id)],
                         [self.login.id])

    def test_the_first_refresh_finds_the_entries_it_made(self):
        self.c10.hidden_override = True
        db.session.commit()
        lu = self.convert()
        before = {e.stream_key: e.id for e in ProviderLineupEntry.query}
        pl.store_lines(lu, [line(10, 'Sports One', 'Sports', file_id='a1'),
                            line(11, 'Sports Two', 'Sports', file_id='a2'),
                            line(12, 'Rare', 'Rare', file_id='a3')])
        db.session.commit()
        self.assertEqual({e.stream_key: e.id for e in ProviderLineupEntry.query}, before)
        self.assertTrue(ProviderLineupEntry.query.filter_by(stream_key='10').one().hidden_override)

    def test_group_members_stay_and_the_one_nobody_carries_is_named(self):
        group = seed.make_group('Sunday', [self.c10, self.c12])
        db.session.commit()
        self.convert()
        self.assertEqual({m.provider_channel_id for m in ChannelGroupMember.query.filter_by(
            group_id=group.id)}, {self.pc['c10'], self.pc['c12']})
        said = [x for x in json.loads(self.conv().report)['lines'] if 'in your merged channels' in x['text']]
        self.assertEqual(said[0]['names'], ['Sunday: Rare'])

    def test_a_scheduled_recording_moves_to_the_account_that_carries_it(self):
        rec = seed.make_recording(name='Game', channel_id=self.c10.id,
                                  start_time=self.now + timedelta(days=1),
                                  stop_time=self.now + timedelta(days=1, hours=3))
        db.session.commit()
        self.convert()
        rec = db.session.get(Recording, rec.id)
        self.assertEqual((rec.channel_id, rec.provider_channel_id), (self.ids['a10'], self.pc['a10']))

    def test_usage_is_the_lineups_and_a_rebuild_agrees(self):
        rec = seed.make_recording(status='COMPLETED', channel_id=self.c10.id)
        start = datetime(2026, 9, 10, 15)
        seed.make_segment(rec, self.c10, start, start + timedelta(hours=1))
        seed.make_segment(rec, self.c10, start, start + timedelta(hours=2), segment_number=2,
                          carrier_account_id=self.alpha.id)
        db.session.commit()
        lu = self.convert()
        self.assertEqual(account_stats.lineup_totals([lu.id])[lu.id]['capture_seconds'], 3600)

        def ledger():
            db.session.expire_all()
            return {(d.account_id, d.lineup_id): d.capture_seconds for d in AccountStatDay.query}
        self.assertEqual(ledger(), {(None, lu.id): 3600, (self.alpha.id, None): 7200})
        account_stats.rebuild_ledger()
        self.assertEqual(ledger(), {(None, lu.id): 3600, (self.alpha.id, None): 7200})
        self.assertEqual({(s.carrier_account_id, s.counted_on_lineup_id)
                          for s in RecordingSegment.query},
                         {(None, lu.id), (self.alpha.id, None)})
        self.assertTrue(any('1.0 h' in t and 'watched were counted on the account' in t
                            for t in self.lines()), self.lines())

    def test_checks_move_to_the_row_that_stays_and_its_score_carries_on(self):
        for hours in (3, 2):
            seed.make_channel_test(self.c10, all_null=False, status='COMPLETED',
                                   test_ended_at=self.now - timedelta(hours=hours), quality_score=80.0)
        seed.make_channel_test(self.c12, all_null=False, status='COMPLETED', quality_score=50.0)
        db.session.commit()
        self.convert()
        self.assertEqual([t.channel_id for t in ChannelTest.query.filter(
            ChannelTest.channel_id == self.ids['a10'])], [self.ids['a10']] * 2)
        self.assertIsNotNone(db.session.get(Channel, self.ids['a10']).health_score)
        self.assertTrue(any('2 checks' in t and 'health scores carry on' in t for t in self.lines()),
                        self.lines())

    def test_its_guide_is_the_providers_first_and_its_listings_stay(self):
        src = seed.make_epg_source(self.curated, kind=EPG_SOURCE_URL, url='http://g.example/x.xml',
                                   name='curated guide')
        for ch in (self.c10, self.c12):
            pc = db.session.get(ProviderChannel, ch.provider_channel_id)
            pc.epg_source_id = src.id
            row = seed.make_epg_entry(ch, title='Kept', offset_minutes=10)
            row.epg_source_id = src.id
        db.session.commit()
        lu = self.convert()
        src = db.session.get(EpgSource, src.id)
        self.assertEqual((src.owner_account_id, src.owner_provider_id), (None, self.northwind.id))
        self.assertEqual(lu.epg_source_id, src.id)
        self.assertEqual({e.provider_channel_id for e in EPGEntry.query.filter_by(title='Kept')},
                         {self.pc['c10'], self.pc['c12']})
        from app.database import ProviderEpgOrder
        first = ProviderEpgOrder.query.filter_by(provider_id=self.northwind.id).order_by(
            ProviderEpgOrder.position).first()
        self.assertEqual(first.source_id, src.id)

    def rule(self, params):
        rule = AutoRule(name='Find', enabled=False, search_params=params)
        db.session.add(rule)
        db.session.commit()
        return rule.id

    def test_a_search_gains_only_a_category_that_brings_nothing_new(self):
        """Sports holds 10 and 11, which "US| SPORTS" finds already. A filter that finds only
        one of them gains nothing."""
        all_of = self.rule('grain=airings&f.cat=US%7C+SPORTS')
        self.a11.category_name = 'Other'
        db.session.commit()
        self.assertEqual(lc._categories_to_add(self.curated, {'US| SPORTS'}), [])
        self.a11.category_name = 'US| SPORTS'
        db.session.commit()
        self.convert()
        from app.auto_rules import parse_search
        cats = next(f for f in parse_search(db.session.get(AutoRule, all_of).search_params).filters
                    if f.key == 'cat')
        self.assertEqual(set(cats.values), {'US| SPORTS', 'Sports'})
        self.assertTrue(any('"Find"' in t and '"Sports"' in t for t in self.lines()), self.lines())

    def test_a_search_on_the_account_looks_at_the_providers_others(self):
        rid = self.rule(f'grain=airings&f.acct={self.curated.id}')
        self.convert()
        from app.auto_rules import parse_search
        accts = next(f for f in parse_search(db.session.get(AutoRule, rid).search_params).filters
                     if f.key == 'acct')
        self.assertEqual(accts.values, (str(self.alpha.id),))

    def test_a_login_list_left_empty_gets_the_account_behind_it(self):
        """An empty list means every account, so taking the last one out would widen it."""
        login = add_feed_login('tv', accounts=json.dumps([self.curated.id]))
        lid = login.id
        self.convert()
        self.assertEqual(json.loads(db.session.get(OutputFeedLogin, lid).accounts), [self.alpha.id])

    def test_a_hide_rule_for_the_account_becomes_always_hide(self):
        db.session.add(ChannelHideRule(account_id=self.curated.id, target=HIDE_TARGET_NAME_GLOB, pattern='*Two*', enabled=True))
        db.session.commit()
        self.convert()
        self.assertEqual(ChannelHideRule.query.filter_by(pattern='*Two*').count(), 0)
        self.assertEqual([e.name for e in ProviderLineupEntry.query.filter_by(hidden_override=True)],
                         ['Sports Two'])

    def test_a_rule_that_was_off_is_named_and_nothing_it_would_hide_is_hidden(self):
        db.session.add(ChannelHideRule(account_id=self.curated.id, target=HIDE_TARGET_NAME_GLOB,
                                       pattern='*Two*', enabled=False))
        db.session.commit()
        self.convert()
        self.assertEqual(ProviderLineupEntry.query.filter_by(hidden_override=True).count(), 0)
        self.assertTrue(any('turned off, is gone with it' in t for t in self.lines()), self.lines())

    def test_what_only_the_list_carried_is_named_where_it_is_lost(self):
        """Its own guide row, its place on the output and a scheduled recording on it. A
        channel with no guide row was on no output, whatever its switch says."""
        self.channel(self.curated, 15, name='Not in the guide')
        self.fold()
        seed.set_on_output(Channel.query.filter_by(name='Not in the guide').one(), True)
        from app.channel_answers import give_guide_row
        give_guide_row(self.c12, 0)
        seed.set_on_output(self.c12, True)
        seed.make_recording(name='Rare show', channel_id=self.c12.id,
                            start_time=self.now + timedelta(days=1),
                            stop_time=self.now + timedelta(days=1, hours=1))
        db.session.commit()
        self.convert()
        said = {x['text']: x['names'] for x in json.loads(self.conv().report)['lines']}
        for part, names in (('lost its own TV Guide row', ['Rare']), ('left the IPTV output', ['Rare']),
                            ('scheduled recording is on a channel', ['Rare show (Rare)'])):
            self.assertIn(names, [n for t, n in said.items() if part in t], (part, said))

    def test_a_rule_that_finds_more_afterward_says_so(self):
        """A filter on the list becomes one on the accounts behind it, which can find more."""
        before = {'rules': {'1': [self.pc['a10']]}}
        db.session.add(AutoRule(id=1, name='Find', enabled=True, search_params='grain=airings'))
        db.session.commit()
        lines = lc._search_lines({}, before, {'rules': {'1': [self.pc['a10'], self.pc['a11']]}})
        self.assertEqual(len(lines), 1)
        self.assertIn('finds 1 channel it did not find before', lines[0]['text'])

    def test_the_search_index_is_fresh_when_it_ends(self):
        from app import search_index
        search_index.rebuild_search_indexes('seed')
        self.convert()
        self.assertEqual({n: search_index.search_index_readiness(n)[0]
                          for n in search_index.SEARCH_INDEX_NAMES},
                         {n: True for n in search_index.SEARCH_INDEX_NAMES})

    def test_the_alert_leads_to_the_report(self):
        lu = self.convert()
        from app.routes.alerts import _resolve_alert_link
        alert = Alert.query.filter_by(alert_type='ACCOUNT_BECAME_LINEUP').one()
        with self.t.app.test_request_context():
            self.assertEqual(_resolve_alert_link(alert),
                             (f'/accounts/lineups/{lu.id}?tab=activity', 'Lineup'))

    def test_deleting_the_lineup_takes_its_usage_and_report(self):
        rec = seed.make_recording(status='COMPLETED', channel_id=self.c10.id)
        start = datetime(2026, 9, 10, 15)
        seed.make_segment(rec, self.c10, start, start + timedelta(hours=1))
        db.session.commit()
        lu = self.convert()
        self.assertEqual(AccountStatDay.query.filter_by(lineup_id=lu.id).count(), 1)
        self.assertEqual(self.client.delete(f'/api/provider-lineups/{lu.id}').status_code, 200)
        db.session.expire_all()
        self.assertEqual(LineupConversion.query.count(), 0)
        self.assertEqual(AccountStatDay.query.filter(AccountStatDay.lineup_id.isnot(None)).count(), 0)


class PhaseTests(_Case):

    def setUp(self):
        super().setUp()
        self.streams()
        self.make_it_a_list()

    def die(self, target, name, when=lambda *a, **kw: True):
        """Run with `name` on `target` failing, then clear the wait: the step it is in has
        done its work up to there."""
        real = getattr(target, name)

        def dying(*args, **kw):
            if when(*args, **kw):
                raise RuntimeError('the box went away')
            return real(*args, **kw)
        with mock.patch.object(target, name, dying):
            self.run_it()
        lc._retry_at.clear()
        conv = self.conv()
        self.assertIn('the box went away', conv.last_error)
        self.assertEqual(Alert.query.filter_by(alert_type='LINEUP_CONVERSION_STOPPED',
                                               dismissed_at=None).count(), 1)
        return conv.phase

    def test_why_it_stopped_names_no_address(self):
        """dev/docs/BUGS.md 2026-12-17 @ 06:42:46 AM - a stopped run stored and alerted the
        exception's text as it was, and a database error prints the values it wrote, the
        lineup's address among them (dev/changelog/2061)."""
        lc.start(self.curated.id)

        def dying(*args, **kw):
            raise RuntimeError(f'INSERT failed for {self.curated.m3u_url}')
        with mock.patch.object(pl, 'place', dying):
            self.run_it()
        lc._retry_at.clear()
        conv = self.conv()
        alert = Alert.query.filter_by(alert_type='LINEUP_CONVERSION_STOPPED').one()
        for text in (conv.last_error, alert.body):
            self.assertIn('INSERT failed for', text)
            self.assertNotIn('nw/secret', text)

    def test_every_step_is_taken_up_where_it_stopped(self):
        """Each step in turn dies late in its own work: the run after it resumes there, says
        so, and ends with what an unbroken run leaves and reports."""
        src = seed.make_epg_source(self.curated, kind=EPG_SOURCE_URL, url='http://g.example/x.xml',
                                   name='curated guide')
        add_feed_login('tv', accounts=json.dumps([self.curated.id, self.alpha.id]))
        rec = seed.make_recording(status='COMPLETED', channel_id=self.c10.id)
        start = datetime(2026, 9, 10, 15)
        seed.make_segment(rec, self.c10, start, start + timedelta(hours=1))
        db.session.commit()
        lc.start(self.curated.id)
        self.assertEqual(self.die(pl, 'place'), LINEUP_CONVERSION_WAITING)
        self.assertEqual(ProviderLineup.query.count(), 0)
        self.assertEqual(self.die(account_stats, 'give_days_to_lineup'), LINEUP_CONVERSION_USAGE)
        # The guide is the provider's and the login's list is rewritten by now.
        self.assertEqual(self.die(pl, 'edit'), LINEUP_CONVERSION_GUIDE)
        self.assertEqual(db.session.get(EpgSource, src.id).owner_provider_id, self.northwind.id)
        self.assertEqual(json.loads(OutputFeedLogin.query.one().accounts), [self.alpha.id])
        self.assertEqual(self.die(lc.RowsHandedOn, 'after'), LINEUP_CONVERSION_DELETE)
        self.assertEqual(self.die(pl, 'add_event', lambda _o, kind, *a, **kw: kind == pl.EVENT_CONVERTED), LINEUP_CONVERSION_REPORT)
        with self.assertLogs('app.lineup_conversion', 'WARNING') as logs:
            self.run_it()
        self.assertIn('resumed at its "report" step', '\n'.join(logs.output))
        self.assertEqual(self.conv().phase, LINEUP_CONVERSION_DONE)
        self.assertEqual((ProviderLineup.query.count(), ProviderLineupEntry.query.count()), (1, 3))
        self.assertEqual(ProviderLineup.query.one().epg_source_id, src.id)
        self.assertEqual(account_stats.lineup_totals([1])[1]['capture_seconds'], 3600)
        self.assertEqual(Alert.query.filter_by(alert_type='LINEUP_CONVERSION_STOPPED',
                                               dismissed_at=None).count(), 0)
        self.assertEqual(Alert.query.filter_by(alert_type='ACCOUNT_BECAME_LINEUP').count(), 1)
        said = ' '.join(self.lines())
        self.assertIn('Its guide "curated guide" belongs to Northwind now', said)
        self.assertIn('taken out of IPTV output login "tv"', said)

    def test_what_follows_the_last_commit_raises_no_standing_alert(self):
        lc.start(self.curated.id)
        with mock.patch('app.channel_collections.queue_refresh_guarded',
                        side_effect=RuntimeError('no')), \
                self.assertLogs('app.lineup_conversion', 'ERROR'):
            self.run_it()
        self.assertEqual(self.conv().phase, LINEUP_CONVERSION_DONE)
        self.assertEqual(Alert.query.filter_by(alert_type='LINEUP_CONVERSION_STOPPED').count(), 0)
        self.assertEqual(Alert.query.filter_by(alert_type='ACCOUNT_BECAME_LINEUP').count(), 1)

    def test_moved_to_another_provider_while_it_waits(self):
        """The lineup, its guide and the report are the provider's it is on when it starts."""
        src = seed.make_epg_source(self.curated, kind=EPG_SOURCE_URL, url='http://g.example/x.xml')
        db.session.commit()
        lc.start(self.curated.id)
        other = links.create_provider('Southwind', [self.alpha.id, self.curated.id])[0]
        db.session.commit()
        self.run_it()
        conv = self.conv()
        self.assertEqual((conv.phase, conv.last_error), (LINEUP_CONVERSION_DONE, None))
        self.assertEqual(conv.provider_id, other.id)
        self.assertEqual(ProviderLineup.query.one().owner_provider_id, other.id)
        self.assertEqual(db.session.get(EpgSource, src.id).owner_provider_id, other.id)

    def test_a_delete_that_fails_at_its_commit_leaves_the_account_whole(self):
        lc.start(self.curated.id)
        with mock.patch.object(lc.RowsHandedOn, 'after', side_effect=RuntimeError('no')):
            self.run_it()
        self.assertEqual(self.conv().phase, LINEUP_CONVERSION_DELETE)
        self.assertEqual(Channel.query.filter_by(account_id=self.curated.id).count(), 3)
        lc._retry_at.clear()
        self.run_it()
        self.assertEqual(self.conv().phase, LINEUP_CONVERSION_DONE)

    def test_an_error_is_left_for_a_while(self):
        lc.start(self.curated.id)
        with mock.patch.object(lc, '_make_lineup', side_effect=RuntimeError('no')) as step:
            self.run_it()
            self.run_it()
        self.assertEqual(step.call_count, 1)

    def test_it_waits_for_a_recording_and_for_one_about_to_start(self):
        rec = seed.make_recording(status='IN_PROGRESS', name='Game', channel_id=self.a10.id)
        db.session.commit()
        lc.start(self.curated.id)
        self.run_it()
        self.assertEqual((self.conv().phase, self.conv().waiting_on),
                         (LINEUP_CONVERSION_WAITING, '"Game" is recording.'))
        rec = db.session.get(Recording, rec.id)
        rec.status, rec.start_time = 'SCHEDULED', self.now + timedelta(minutes=5)
        rec.stop_time = self.now + timedelta(hours=2)
        db.session.commit()
        self.assertEqual(lc.quiet_reason(), '"Game" is about to record.')
        rec.start_time = self.now + timedelta(hours=1)
        db.session.commit()
        self.assertIsNone(lc.quiet_reason())

    def test_it_waits_behind_a_sync(self):
        from app import admission
        ticket = admission.try_start(admission.KIND_SYNC, '"other"')
        self.addCleanup(admission.release, ticket)
        lc.start(self.curated.id)
        self.run_it()
        self.assertEqual(self.conv().phase, LINEUP_CONVERSION_WAITING)
        self.assertTrue(self.conv().waiting_on)

    def test_an_account_that_stopped_being_a_list_stays_one(self):
        lc.start(self.curated.id)
        self.hold(self.curated, self.own, enabled=True)
        self.run_it()
        self.assertEqual(self.conv().phase, LINEUP_CONVERSION_OFF)
        self.assertEqual(ProviderLineup.query.count(), 0)
        self.assertIsNotNone(db.session.get(Account, self.curated.id))

    def partway(self):
        lc.start(self.curated.id)
        with mock.patch.object(lc, '_delete_account', side_effect=lc.Busy('a sync is running.')):
            self.run_it()
        self.assertEqual(self.conv().phase, LINEUP_CONVERSION_DELETE)
        return ProviderLineup.query.one()

    def test_partway_nothing_may_be_deleted_moved_synced_or_refreshed(self):
        lu = self.partway()
        cid, pid = self.curated.id, self.northwind.id
        for method, url in (('delete', f'/api/accounts/{cid}'),
                            ('delete', f'/api/provider-lineups/{lu.id}'),
                            ('delete', f'/api/providers/{pid}/accounts/{cid}'),
                            ('delete', f'/api/providers/{pid}')):
            r = getattr(self.client, method)(url, json={'keep_sources': True})
            self.assertEqual(r.status_code, 409, (url, r.get_json()))
            self.assertIn('being turned into a lineup', r.get_json()['error'], url)
        with mock.patch('app.provider_lineups.refresh_standalone') as fetch:
            r = self.client.post(f'/api/provider-lineups/{lu.id}/refresh')
        fetch.assert_not_called()
        self.assertFalse(r.get_json()['refresh_started'])
        self.assertIn('still being set up', r.get_json()['message'])
        from app.routes.accounts import _start_sync
        started, said, _c = _start_sync(db.session.get(Account, cid))
        self.assertFalse(started)
        self.assertIn('being turned into a lineup', said)
        self.assertIsNotNone(db.session.get(Account, cid))

    def test_a_scheduled_sync_leaves_it_alone(self):
        from app.accounts import sync_account
        self.partway()
        with mock.patch('app.accounts._do_sync') as do:
            sync_account(self.t.app, self.curated.id)
        do.assert_not_called()

    def test_deleting_the_account_before_it_starts_drops_the_conversion(self):
        lc.start(self.curated.id)
        self.assertEqual(self.client.delete(f'/api/accounts/{self.curated.id}').status_code, 200)
        db.session.expire_all()
        self.assertEqual(LineupConversion.query.count(), 0)


class PromptTests(_Case):

    def ask(self, method, url, body=None, account=None):
        """The request is refused with the question and changes nothing; sent again with the
        account's id it goes through and the conversion is registered."""
        account = account or self.curated.id
        before = self.state()
        r = getattr(self.client, method)(url, json=body or {})
        self.assertEqual(r.status_code, 409, r.get_json())
        asked = r.get_json()['becomes_lineup']
        self.assertEqual(asked['account_id'], account)
        self.assertEqual(self.state(), before)
        self.assertEqual(LineupConversion.query.count(), 0)
        r = getattr(self.client, method)(url, json={**(body or {}), 'become_lineup': [account]})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertIn('is being turned into a lineup', r.get_json()['message'])
        conv = self.conv()
        self.assertEqual((conv.account_id, conv.started_by), (account, LINEUP_CONVERSION_BY_PERSON))
        return asked

    def state(self):
        db.session.expire_all()
        return (sorted((r.account_id, r.login_id, r.enabled) for r in AccountLogin.query),
                sorted((h.id, h.enabled) for h in AccountHost.query),
                sorted((a.id, a.provider_id) for a in Account.query))

    def test_turning_its_own_login_off(self):
        self.hold(self.curated, self.login)
        asked = self.ask('post', f'/api/accounts/{self.curated.id}/logins/{self.own.id}/enabled',
                         {'enabled': False})
        self.assertIn('northwind-alpha', asked['text'])
        self.assertIn('Northwind', asked['text'])

    def test_turning_the_borrowed_login_on(self):
        self.hold(self.curated, self.login, enabled=False)
        self.hold(self.curated, self.own, enabled=False)
        self.ask('post', f'/api/accounts/{self.curated.id}/logins/{self.login.id}/enabled',
                 {'enabled': True})

    def test_sharing_a_login_onto_it(self):
        self.hold(self.curated, self.own, enabled=False)
        self.ask('post', f'/api/logins/{self.login.id}/share', {'account_id': self.curated.id})

    def test_removing_its_last_login_of_its_own(self):
        self.make_it_a_list()
        spare = self.make_login(self.curated, 'spare')
        db.session.commit()
        self.ask('delete', f'/api/accounts/{self.curated.id}/logins/{spare.id}')

    def test_turning_the_files_host_off(self):
        AccountLogin.query.filter_by(account_id=self.curated.id).delete()
        self.hold(self.curated, self.login)
        self.host(self.curated, on=True)
        db.session.add(AccountHost(account_id=self.curated.id, host='b.example', position=1))
        db.session.commit()
        row = AccountHost.query.filter_by(from_playlist=True).one()
        self.ask('post', f'/api/accounts/{self.curated.id}/hosts/{row.id}/enabled', {'enabled': False})

    def test_putting_it_on_a_provider(self):
        self.make_it_a_list()
        for a in (self.alpha, self.curated):
            db.session.get(Account, a.id).provider_id = None
        db.session.get(Account, self.alpha.id).provider_id = self.northwind.id
        db.session.commit()
        self.ask('post', f'/api/providers/{self.northwind.id}/accounts',
                 {'account_id': self.curated.id})

    def test_creating_a_provider_around_it(self):
        self.make_it_a_list()
        for a in (self.alpha, self.curated):
            db.session.get(Account, a.id).provider_id = None
        db.session.commit()
        self.ask('post', '/api/providers', {'name': 'Southwind',
                                            'account_ids': [self.alpha.id, self.curated.id]})

    def test_a_move_that_drops_the_share_asks_nothing(self):
        """The login is alpha's, on another provider: the share goes with the move, and an
        account with nothing on is no list."""
        self.make_it_a_list()
        harbor = links.create_provider('Harbor', [self.harbor.id])[0]
        r = self.client.post(f'/api/providers/{harbor.id}/accounts',
                             json={'account_id': self.curated.id})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(LineupConversion.query.count(), 0)

    def test_an_ordinary_change_asks_nothing(self):
        r = self.client.post(f'/api/logins/{self.login.id}/share',
                             json={'account_id': self.curated.id})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(LineupConversion.query.count(), 0)

    def test_one_a_sync_made_is_offered_on_its_page(self):
        self.make_it_a_list()
        page = self.client.get(f'/accounts/{self.curated.id}').get_data(as_text=True)
        self.assertIn('data-act="become-lineup"', page)
        self.assertNotIn('data-act="become-lineup"',
                         self.client.get(f'/accounts/{self.alpha.id}').get_data(as_text=True))
        self.ask('post', f'/api/accounts/{self.curated.id}/become-lineup')
        page = self.client.get(f'/accounts/{self.curated.id}').get_data(as_text=True)
        self.assertNotIn('data-act="become-lineup"', page)
        self.assertIn('This account is being turned into a lineup', page)
        self.assertEqual(self.client.post(f'/api/accounts/{self.curated.id}/become-lineup',
                                          json={'become_lineup': [self.curated.id]}).status_code, 409)

    def test_an_account_that_is_no_list_is_refused(self):
        r = self.client.post(f'/api/accounts/{self.alpha.id}/become-lineup',
                             json={'become_lineup': [self.alpha.id]})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(LineupConversion.query.count(), 0)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(shutil.which('node'), 'node is not on PATH')
class PromptDialogTests(unittest.TestCase):
    """jsonFetch asks the question wherever the change was made from."""

    @classmethod
    def setUpClass(cls):
        proc = subprocess.run(['node', os.path.join(REPO, 'tests', 'support', 'lineup_prompt.mjs'),
                               REPO], capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-4000:]}')
        cls.obs = json.loads(proc.stdout)

    def test_yes_sends_the_same_change_again_with_the_answer(self):
        o = self.obs['yes']
        self.assertEqual(self.obs['errors'], [])
        self.assertEqual(o['dialogs'][0]['buttons'], ['Cancel', 'Turn into a lineup'])
        self.assertIn('Turn list 4 into a lineup?', o['dialogs'][0]['text'])
        self.assertEqual([s['body'] for s in o['sent']],
                         [{'enabled': False}, {'enabled': False, 'become_lineup': [4]}])
        self.assertEqual(o['result']['message'], 'Done.')

    def test_cancel_and_escape_send_nothing_more(self):
        for how in ('cancel', 'escape'):
            o = self.obs[how]
            self.assertEqual(len(o['sent']), 1, how)
            self.assertEqual(o['error'], {'message': 'Nothing was changed.', 'cancelled': True}, how)

    def test_a_request_with_no_body_and_two_lists_at_once(self):
        self.assertEqual(self.obs['bodyless']['sent'][1],
                         {'method': 'DELETE', 'body': {'become_lineup': [4]}})
        self.assertEqual(self.obs['two']['sent'][2]['body']['become_lineup'], [4, 9])


class PageTests(_Case):

    def setUp(self):
        super().setUp()
        self.streams()
        self.make_it_a_list()

    def page(self, url):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, url)
        return r.get_data(as_text=True)

    def test_while_it_goes_on(self):
        lc.start(self.curated.id)
        self.assertIn('Becoming a lineup', self.page('/accounts'))
        with mock.patch.object(lc, '_delete_account', side_effect=lc.Busy('a sync is running.')):
            self.run_it()
        lu = ProviderLineup.query.one()
        self.assertEqual(view.owner_card(pl.provider_owner(self.northwind.id))['lineups'][0]['state'],
                         view.STATE_SETUP)
        self.assertIn('Being set up', self.page('/accounts'))
        page = self.page(f'/accounts/lineups/{lu.id}')
        self.assertIn('northwind-curated is being turned into a lineup. Waiting: a sync is running.',
                      page)

    def test_the_report_and_the_old_usage(self):
        rec = seed.make_recording(status='COMPLETED', channel_id=self.c10.id)
        start = datetime.utcnow() - timedelta(days=2)
        seed.make_segment(rec, self.c10, start, start + timedelta(hours=1))
        db.session.commit()
        lu = self.convert()
        page = self.page(f'/accounts/lineups/{lu.id}?tab=activity')
        for needle in ('id="lu-report"', 'id="lu-old-usage"', 'From an account to a lineup'):
            self.assertIn(needle, page)
        self.assertIn('&#34;was_account&#34;: true', page)
        self.assertIn('an account that is a lineup now, is not in these numbers',
                      self.page(f'/accounts/{self.alpha.id}'))
        detail = self.page(f'/recordings/{rec.id}')
        self.assertIn('data-seg-lineup', detail)

    def test_a_lineup_added_as_one_has_neither(self):
        lu = pl.add(pl.provider_owner(self.northwind.id), 'Plain', 'https://l.example/x')
        db.session.commit()
        page = self.page(f'/accounts/lineups/{lu.id}?tab=activity')
        self.assertNotIn('id="lu-report"', page)
        self.assertNotIn('id="lu-old-usage"', page)


class MigrationTests(unittest.TestCase):

    def test_187_keeps_every_day_and_lets_one_be_a_lineups(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        cur = conn.cursor()
        cur.execute('CREATE TABLE accounts (id INTEGER PRIMARY KEY)')
        cur.execute('CREATE TABLE channel_events (id INTEGER PRIMARY KEY)')
        ddl = migrations._ACCOUNT_STAT_DAYS_187_DDL
        new = [ln.split()[0] for ln in ddl.splitlines()[1:] if ln.strip()[:1].islower()]
        old = [c for c in new if c not in ('lineup_id',)]
        cur.execute('CREATE TABLE account_stat_days (' + ', '.join(
            'id INTEGER PRIMARY KEY' if c == 'id' else f'{c} NOT NULL DEFAULT 0' for c in old) + ')')
        cur.executemany('INSERT INTO account_stat_days (account_id, day) VALUES (?, ?)',
                        [(1, '2026-09-10'), (2, '2026-09-10')])
        conn.commit()
        migrations._m187_list_accounts(conn, cur)
        migrations._m187_list_accounts(conn, cur)
        self.assertEqual(cur.execute('SELECT account_id, lineup_id, day FROM account_stat_days '
                                     'ORDER BY id').fetchall(),
                         [(1, None, '2026-09-10'), (2, None, '2026-09-10')])
        cur.execute('UPDATE account_stat_days SET account_id = NULL, lineup_id = 5 WHERE account_id = 1')
        for owners in ((None, None), (2, 5)):
            with self.assertRaises(sqlite3.IntegrityError):
                cur.execute('UPDATE account_stat_days SET account_id = ?, lineup_id = ? '
                            'WHERE lineup_id = 5', owners)
        self.assertEqual(cur.execute('SELECT name, completed_at FROM migration_backfills').fetchall(),
                         [(migrations._BF_LIST_ACCOUNTS, None)])


if __name__ == '__main__':
    unittest.main()
