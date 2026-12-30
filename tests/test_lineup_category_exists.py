"""A category only a lineup has is one that exists (dev/docs/BUGS.md 2026-12-29, "A search naming a
lineup's category was told the category no longer exists").

  - CollectionPageTests: a channel collection's page does not call it gone, and still says so of a
    category nothing has.
  - RuleTests: an auto-record rule whose search names it runs and schedules.

Throwaway temp SQLite database.

  python3 -m unittest tests.test_lineup_category_exists
"""
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.lineups import line  # noqa: E402
from tests.support.seed import make_account, make_channel, make_epg_entry  # noqa: E402

from app import (account_links, admission, auto_rules, channel_collections, db,  # noqa: E402
                 duplicate_streams, provider_lineups)
from app.database import AutoRule, ProviderLineupEntry, Recording  # noqa: E402

GONE = 'no longer exist'


class _Case(unittest.TestCase):
    """One channel its account files under Raw. The provider's lineup lists it under Curated, and
    a second one under Tucked away on a hidden line."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(admission.reset_for_tests)
        account = make_account('Acct', last_sync_at=datetime.utcnow())
        self.channel = self.raw(account, 10, 'Cinema')
        self.raw(account, 11, 'Other')
        db.session.commit()
        provider = account_links.create_provider('Northwind', [account.id])[0]
        duplicate_streams.recompute()
        db.session.commit()
        owner = provider_lineups.provider_owner(provider.id)
        self.lineup = provider_lineups.add(owner, 'List', 'https://lists.example/one')
        db.session.commit()
        provider_lineups.store_lines(self.lineup, [line(10, 'Cinema', category='Curated'),
                                                   line(11, 'Other', category='Tucked away')])
        db.session.commit()
        provider_lineups.set_entry_hidden_override(
            ProviderLineupEntry.query.filter_by(category='Tucked away').one(), True)
        provider_lineups.place(owner)
        db.session.commit()
        db.session.expire_all()

    def raw(self, account, sid, name):
        ch = make_channel(account, name=name, category_name='Raw', last_seen_at=datetime.utcnow(),
                          provider_channel=False)
        ch.stream_url = ch.raw_stream_url = f'http://acct.example/live/u/p/{sid}.ts'
        ch.provider_stream_id = str(sid)
        return ch

    def missing(self, params):
        state = channel_collections.parse_search(params)
        return auto_rules.missing_names(state, auto_rules.known_names([state]))


class CollectionPageTests(_Case):
    def page(self, params):
        coll_id = channel_collections.make_collection('Films', params)['id']
        db.session.remove()
        res = self.t.client.get(f'/channel-collections/{coll_id}?tab=settings')
        self.assertEqual(res.status_code, 200)
        return res.get_data(as_text=True)

    def test_a_lineups_category_is_not_called_gone(self):
        html = self.page('f.cat=Curated')
        self.assertIn('Curated', html)
        self.assertNotIn(GONE, html)

    def test_a_category_nothing_has_is_the_only_one_called_gone(self):
        html = self.page('f.cat=Curated&f.cat=Raw&f.cat=Nowhere')
        self.assertIn('Its search names the category &#34;Nowhere&#34;, which no longer exists.', html)
        self.assertEqual(html.count('(no longer exists)'), 1)

    def test_a_category_whose_lines_are_all_hidden_is_still_there(self):
        self.assertEqual(self.missing('f.cat=Tucked+away'), '')

    def test_a_lineup_that_is_off_has_no_categories(self):
        self.lineup.enabled = False
        db.session.commit()
        self.assertIn('"Curated"', self.missing('f.cat=Curated'))


class RuleTests(_Case):
    def test_a_rule_naming_a_lineups_category_runs_and_schedules(self):
        start = (datetime.utcnow() + timedelta(hours=5)).replace(second=0, microsecond=0)
        make_epg_entry(self.channel, title='Cup Final', start_time=start, duration_minutes=60)
        db.session.commit()
        with patch('app.record_plan.schedule_recording'):
            rule_id = auto_rules.create_rule(auto_rules.read_rule_values(
                {'name': 'Cup', 'search': 'grain=airings&q=Cup&f.cat=Curated'}))
            auto_rules.evaluate_now(rule_id)
        db.session.expire_all()
        self.assertIsNone(db.session.get(AutoRule, rule_id).last_error)
        self.assertEqual(Recording.query.filter_by(rule_id=rule_id).count(), 1)


if __name__ == '__main__':
    unittest.main()
