"""A lineup's repeated headings and the hide rule for them (dev/changelog/2471,
DESIGN-channel-hiding.md 9e): one stream a lineup lists under a great many names.

  - FindTests: what counts as a heading, and which line stays.
  - HidingTests: the rule beside a person's answers and the other rules, across a refresh, a sync
    and a provider's several accounts; the line in the lineup's activity.
  - ApiTests: one rule, a whole number, for every lineup; its preview and its count.
  - UpgradeTests: the seed and migration 229.

Runs against a throwaway app - never the live dvr.db. No network.
  python3 -m unittest tests.test_lineup_headings
"""
import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_hiding, db, lineup_headings  # noqa: E402
from app import account_links as links  # noqa: E402
from app import migrations as M  # noqa: E402
from app import provider_lineups as pl  # noqa: E402
from app.database import (  # noqa: E402
    Account, Channel, ChannelHideRule, LINEUP_CONVERSION_WAITING, LineupConversion,
    ProviderChannel, ProviderLineup, ProviderLineupEntry, ProviderLineupEvent)
from tests.support import seed  # noqa: E402
from tests.support.lineups import LineupCase, line  # noqa: E402

STATES = ('ALABAMA', 'ALASKA', 'ARIZONA', 'OHIO')
BASE = '/api/channel-hide-rules'


class _Case(LineupCase):

    def setUp(self):
        super().setUp()
        ChannelHideRule.query.delete()
        db.session.commit()

    def rule(self, limit=3, **kw):
        rule = ChannelHideRule(target='lineup_repeat', pattern=str(limit), **kw)
        db.session.add(rule)
        db.session.commit()
        return rule

    def nbc(self, *extra, name='US: NBC PHILADELPHIA HD'):
        """Stream 10 on both accounts under `name`; a lineup lists it as four states and
        under each of `extra`."""
        self.channel(self.alpha, 10, name)
        self.channel(self.bravo, 10, name)
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, n) for n in STATES + extra])
        return lu

    def shown(self, lu):
        db.session.expire_all()
        return [e.name for e in ProviderLineupEntry.query.filter_by(lineup_id=lu.id, hidden=False)
                .order_by(ProviderLineupEntry.position)]

    def said(self):
        return [e.detail for e in ProviderLineupEvent.query.filter_by(kind=pl.EVENT_NO_LINE_LEFT)
                .order_by(ProviderLineupEvent.id)]

    def apply(self):
        self.assertTrue(channel_hiding.materialize('test').granted)
        db.session.expire_all()


class FindTests(_Case):

    def test_the_line_with_the_accounts_name_stays(self):
        self.rule()
        lu = self.nbc('NBC PHILADELPHIA')
        self.assertEqual(self.shown(lu), ['NBC PHILADELPHIA'])
        named = db.session.query(ProviderChannel.name).filter_by(stream_key='10').scalar()
        self.assertEqual(named, 'NBC PHILADELPHIA')
        self.assertEqual(self.said(), [])

    def test_the_limit_is_more_than_and_counts_names_not_lines(self):
        lu = self.nbc()
        self.assertEqual(lineup_headings.find(lu, 4), [])
        self.assertEqual([s.names for s in lineup_headings.find(lu, 3)], [4])
        # One name however often it is listed, in any case and spacing.
        self.store(lu, [line(10, n, c) for n in ('ESPN', 'espn', ' ESPN ') for c in 'ABC'])
        self.assertEqual(lineup_headings.find(lu, 1), [])

    def test_each_lineup_is_counted_by_itself(self):
        self.nbc()
        other = self.lineup('Second')
        self.store(other, [line(10, 'TEXAS'), line(10, 'UTAH')])
        self.assertEqual(lineup_headings.find(other, 3), [])

    def test_another_providers_channel_with_the_same_id_does_not_name_it(self):
        harbor = seed.make_account(name='harbor', last_sync_at=self.now)
        db.session.commit()
        links.create_provider('Harbor', [harbor.id])
        self.channel(harbor, 10, 'OHIO')
        self.rule()
        self.assertEqual(self.shown(self.nbc('NBC PHILADELPHIA')), ['NBC PHILADELPHIA'])

    def test_any_accounts_name_keeps_its_line(self):
        self.rule()
        self.channel(self.alpha, 10, 'US: NBC PHILADELPHIA HD')
        self.channel(self.bravo, 10, 'WCAU 10')
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, n) for n in STATES + ('NBC Philadelphia', 'WCAU 10')])
        self.assertEqual(self.shown(lu), ['NBC Philadelphia', 'WCAU 10'])

    def test_a_name_in_another_script_matches_as_written(self):
        self.rule()
        self.assertEqual(self.shown(self.nbc('Первый канал', name='ПЕРВЫЙ КАНАЛ')), ['Первый канал'])


class HidingTests(_Case):

    def test_a_persons_answer_wins_both_ways(self):
        self.rule()
        lu = self.nbc('NBC PHILADELPHIA')
        by = {e.name: e for e in ProviderLineupEntry.query.filter_by(lineup_id=lu.id)}
        pl.set_entry_hidden_override(by['OHIO'], False)
        pl.set_entry_hidden_override(by['NBC PHILADELPHIA'], True)
        db.session.commit()
        self.assertEqual(self.shown(lu), ['OHIO'])

    def test_a_line_a_pattern_hides_keeps_that_reason_and_is_not_counted(self):
        self.rule()
        db.session.add(ChannelHideRule(target='name_glob', pattern='##*##'))
        db.session.commit()
        lu = self.nbc('## NBC ##')
        why = {e.name: e.hidden_reason for e in ProviderLineupEntry.query.filter_by(lineup_id=lu.id)}
        self.assertEqual((why['## NBC ##'], why['OHIO']), ('name_glob', 'lineup_repeat'))
        self.assertEqual(lineup_headings.preview(3)['lines'], 4)

    def test_the_count_is_the_same_before_and_after_the_rule_is_applied(self):
        self.nbc('NBC PHILADELPHIA')
        before = lineup_headings.preview(3)
        self.rule()
        self.apply()
        self.assertEqual(lineup_headings.preview(3), before)
        self.assertEqual((before['lines'], before['streams'][0]['keeps']), (4, ['NBC PHILADELPHIA']))

    def test_turning_it_off_or_a_stream_of_its_own_brings_a_line_back(self):
        rule = self.rule()
        lu = self.nbc()
        self.assertEqual(self.shown(lu), [])
        self.store(lu, [line(10, n) for n in STATES[:3]] + [line(11, 'OHIO')])
        self.assertEqual(self.shown(lu), list(STATES))
        self.store(lu, [line(10, n) for n in STATES])
        self.assertEqual(self.shown(lu), [])
        rule.enabled = False
        db.session.commit()
        self.apply()
        self.assertEqual(self.shown(lu), list(STATES))

    def test_a_refresh_that_leaves_a_channel_with_no_line_says_so_once(self):
        self.rule()
        lu = self.nbc()
        self.assertEqual(len(self.said()), 1)
        self.assertIn('"US: NBC PHILADELPHIA HD"', self.said()[0])
        self.assertIn('1 channel in "Curated" has no line left', self.said()[0])
        self.store(lu, [line(10, n) for n in STATES + ('TEXAS',)])
        self.assertEqual(len(self.said()), 1, 'said again though nothing changed')
        self.store(lu, [line(10, n) for n in STATES + ('NBC PHILADELPHIA',)])
        self.store(lu, [line(10, n) for n in STATES])
        self.assertEqual(len(self.said()), 2, 'left again, and not said')

    def test_saving_the_rule_says_it_too(self):
        self.nbc()
        self.assertEqual(self.said(), [])
        self.rule()
        self.apply()
        self.assertEqual(len(self.said()), 1)

    def test_a_sync_that_learns_the_name_brings_the_line_back(self):
        """A lineup refreshed before its accounts first synced knows no name for the stream."""
        self.rule()
        lu = self.lineup()
        self.store(lu, [line(10, n) for n in STATES + ('NBC PHILADELPHIA',)])
        self.assertEqual(self.shown(lu), [])
        self.channel(self.alpha, 10, 'US: NBC PHILADELPHIA HD')
        self.fold()
        self.assertEqual(self.shown(lu), ['NBC PHILADELPHIA'])

    def test_no_channel_row_is_hidden_by_it(self):
        self.rule()
        lu = self.nbc()
        self.apply()
        self.assertEqual(self.shown(lu), [])
        self.assertEqual(Channel.query.filter_by(hidden=True).count(), 0)


    def test_an_account_that_leaves_the_provider_stops_naming_the_line(self):
        self.rule()
        self.channel(self.alpha, 10, 'WCAU 10')
        self.channel(self.bravo, 10, 'US: NBC PHILADELPHIA HD')
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, n) for n in STATES + ('NBC PHILADELPHIA', 'WCAU 10')])
        self.assertEqual(self.shown(lu), ['NBC PHILADELPHIA', 'WCAU 10'])
        db.session.get(Account, self.alpha.id).provider_id = None
        self.fold()
        self.assertEqual(self.shown(lu), ['NBC PHILADELPHIA'])

    def test_an_account_becoming_a_lineup_does_not_name_its_own_headings(self):
        """Its rows are the curated list: "OHIO" is what it calls the stream."""
        self.rule()
        self.channel(self.alpha, 10, 'US: NBC PHILADELPHIA HD')
        self.channel(self.bravo, 10, 'OHIO')
        db.session.add(LineupConversion(
            account_id=self.bravo.id, account_name='bravo', provider_id=self.northwind.id,
            started_by='person', phase=LINEUP_CONVERSION_WAITING))
        self.fold()
        lu = self.lineup()
        self.store(lu, [line(10, n) for n in STATES + ('NBC PHILADELPHIA',)])
        self.assertEqual(self.shown(lu), ['NBC PHILADELPHIA'])

    def test_a_channel_another_lineup_shows_is_not_said_to_be_hidden(self):
        other = self.lineup('Second')
        self.store(other, [line(10, 'NBC PHILADELPHIA')])
        self.rule()
        self.nbc()
        self.assertEqual(self.said(), [])
        self.assertEqual([s['left_out'] for s in lineup_headings.preview(3)['streams']], [False])
        other = db.session.get(ProviderLineup, other.id)
        other.enabled = False
        db.session.commit()
        self.assertEqual([s['left_out'] for s in lineup_headings.preview(3)['streams']], [True])

    def test_a_lineup_that_is_off_says_nothing(self):
        self.rule()
        lu = self.lineup()
        lu.enabled = False
        db.session.commit()
        self.store(lu, [line(10, n) for n in STATES])
        self.assertEqual(self.shown(lu), [])
        self.assertEqual(self.said(), [])


class ApiTests(_Case):

    def post(self, path='', **body):
        return self.client.post(BASE + path, json={'target': 'lineup_repeat', **body})

    def test_the_preview_names_what_goes_what_stays_and_what_is_left_with_nothing(self):
        self.nbc()
        got = self.post('/preview', pattern='3').get_json()['headings']
        self.assertEqual((got['lines'], got['lineups']), (4, ['Curated']))
        s = got['streams'][0]
        self.assertEqual((s['name'], s['names'], s['hides'], s['keeps'], s['left_out']),
                         ('US: NBC PHILADELPHIA HD', 4, list(STATES), [], True))

    def test_saving_applies_it_and_the_row_counts_lines(self):
        lu = self.nbc('NBC PHILADELPHIA')
        got = self.post(pattern=' 3 ').get_json()
        self.assertEqual((got['rule']['pattern'], got['rule']['headings']),
                         ('3', {'lines': 4, 'lineups': ['Curated']}))
        self.assertEqual(self.shown(lu), ['NBC PHILADELPHIA'])
        page = self.client.get('/channels/hide-rules')
        self.assertEqual(page.status_code, 200)

    def test_there_is_one_and_it_is_for_every_lineup(self):
        self.assertEqual(self.post(pattern='20', account_id=self.alpha.id).status_code, 400)
        rule_id = self.post(pattern='20').get_json()['rule']['id']
        self.assertEqual(self.post(pattern='30').status_code, 409)
        self.assertEqual(self.client.patch(f'{BASE}/{rule_id}', json={'pattern': '30'}).status_code, 200)
        self.assertEqual(self.client.patch(
            f'{BASE}/{rule_id}', json={'account_id': self.alpha.id}).status_code, 400)

    def test_the_limit_is_a_whole_number(self):
        for bad in ('0', '-1', '2.5', 'x', '²', '٣', '', '9' * 30, 20):
            self.assertEqual(self.post(pattern=bad).status_code, 400, repr(bad))


class UpgradeTests(_Case):

    def test_the_step_writes_the_seeds_rule_once_and_owes_the_pass(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        cur = conn.cursor()
        cur.execute('CREATE TABLE channel_hide_rules (id INTEGER PRIMARY KEY, account_id INTEGER, '
                    'target TEXT, pattern TEXT, enabled BOOLEAN, created_at DATETIME)')
        M._m229_lineup_heading_rule(conn, cur)
        M._m229_lineup_heading_rule(conn, cur)
        rows = cur.execute('SELECT account_id, target, pattern, enabled FROM channel_hide_rules')
        self.assertEqual(rows.fetchall(),
                         [(None, 'lineup_repeat', str(lineup_headings.DEFAULT_LIMIT), 1)])
        self.assertTrue(M._backfill_pending(cur, M._BF_LINEUP_HEADING_RULE))

    def test_the_first_start_after_it_hides_and_says_what_went(self):
        lu = self.nbc()
        self.rule()
        db.session.execute(db.text(M._BACKFILL_LEDGER_DDL))
        db.session.execute(db.text(
            "INSERT OR REPLACE INTO migration_backfills (name, registered_at) VALUES (:n, 'x')"),
            {'n': M._BF_LINEUP_HEADING_RULE})
        db.session.commit()
        channel_hiding.apply_lineup_heading_rule()
        self.assertEqual(self.shown(lu), [])
        self.assertEqual(len(self.said()), 1)
        self.assertFalse(M.obligation_pending(M._BF_LINEUP_HEADING_RULE))


class SeedTests(LineupCase):

    def test_a_new_install_has_the_rule(self):
        self.assertEqual([(r.account_id, r.pattern, r.enabled) for r in
                          ChannelHideRule.query.filter_by(target='lineup_repeat')],
                         [(None, '20', True)])


if __name__ == '__main__':
    unittest.main()
