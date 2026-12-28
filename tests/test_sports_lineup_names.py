"""What a lineup's own lines tell the sports matcher beside a channel's name and guide:

  - OldNameTests: a name with its date left off is not matched to the pair's next game when the same
    stream's dated name is over (dev/docs/BUGS.md, "An old event channel was offered").
  - SharedEventIdTests: lines sharing an event id share a league, so a copy of a game in a general
    category is matched from its own guide listing.

Made-up leagues and teams. Throwaway temp SQLite database.

  python3 -m unittest tests.test_sports_lineup_names
"""
import json
import os
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.seed import make_epg_entry  # noqa: E402
from tests.test_sports_name_match import FACEOFF, NOW, NameCase  # noqa: E402

from app import account_links, db, provider_lineups  # noqa: E402
from app.database import (  # noqa: E402
    EPGEntry, ProviderLineupEntry, SPORTS_MATCH_KIND_GUIDE, SPORTS_MATCH_STRONG, SportsLeagueCategory, SportsMatch,
    SportsTeam)


class _Case(NameCase):
    def setUp(self):
        super().setUp()
        provider = account_links.create_provider('Northwind', [self.account.id])[0]
        self.lineup = provider_lineups.add(provider_lineups.provider_owner(provider.id), 'Curated',
                                           'https://lists.example/one')
        db.session.commit()

    def line(self, channel, name, category='Sports', **kw):
        n = ProviderLineupEntry.query.count()
        db.session.add(ProviderLineupEntry(lineup_id=self.lineup.id, position=n, stream_key=f's{n}', name=name,
                                           category=category, provider_channel_id=channel.provider_channel_id, **kw))
        db.session.commit()

    def guide(self, event):
        return SportsMatch.query.filter_by(event_id=event.id, kind=SPORTS_MATCH_KIND_GUIDE, gone_since=None).all()


class OldNameTests(_Case):
    OLD = 'PHL: Blackhawks vs Lightning @ Oct 19 6:10 PM :Pretend+  142'
    BARE = 'PHL: Blackhawks vs Lightning'

    def test_a_bare_name_beside_an_old_dated_one_is_not_the_next_game(self):
        event = self.game(11, 12)
        self.line(self.channel(self.OLD), self.BARE)
        self.run_match()
        self.assertEqual(self.named(event, gone_since=None), [])

    def test_a_match_stored_before_is_taken_back(self):
        event = self.game(11, 12)
        ch = self.channel('Pretend+ 142')
        self.line(ch, self.BARE)
        self.run_match()
        self.assertEqual(len(self.named(event, gone_since=None)), 1)
        self.rename(ch, self.OLD)
        self.run_match(NOW + timedelta(minutes=5))
        self.assertEqual(self.named(event, gone_since=None), [])

    def test_a_bare_name_still_counts_when_the_accounts_name_is_of_another_game(self):
        """The curated name is the current one there (dev/changelog/1579)."""
        event = self.game(11, 12)
        self.line(self.channel('PHL: Owls vs Comets @ Oct 19 6:10 PM :Pretend+  142'), self.BARE)
        self.run_match()
        self.assertEqual(len(self.named(event)), 1)

    def test_a_bare_name_still_counts_beside_a_dated_one_that_is_not_over(self):
        event = self.game(11, 12)
        ch = self.channel(self.OLD)
        self.line(ch, self.BARE)
        self.line(ch, 'PHL: Blackhawks vs Lightning @ Nov 8 1:00 PM :Pretend+  142')
        self.run_match()
        self.assertEqual(len(self.named(event)), 1)

    def test_another_streams_old_name_says_nothing(self):
        event = self.game(11, 12)
        self.channel(self.OLD)
        self.line(self.channel('Pretend+ 143'), self.BARE)
        self.run_match()
        self.assertEqual(len(self.named(event)), 1)


class SharedEventIdTests(_Case):
    def setUp(self):
        super().setUp()
        # A league of schools: its teams' full names are not enough to say the league.
        self.college = self.league(9003, ['NCAA Division 1 Pretendball'])
        for tid, full, more in ((21, 'Dunmore', 'Dunmore Blue Foxes'), (22, 'Westbrook', 'Westbrook Wildcats')):
            self.teams[tid] = full
            db.session.add(SportsTeam(tsdb_id=tid, full_name=full, names=json.dumps([full, more]), last_looked_up=NOW))
        db.session.commit()
        self.tie(self.college, 'College Pretendball')
        self.event = self.game(21, 22, league=self.college)
        self.home = self.channel('College 01')
        self.copy = self.channel('General+ 07')
        make_epg_entry(self.copy, title='Westbrook Wildcats @ No. 14 Dunmore Blue Foxes', start_time=FACEOFF,
                       duration_minutes=150)
        db.session.commit()

    def ids(self, home='teamarr-event-401', copy='teamarr-event-401', **kw):
        self.line(self.home, 'Westbrook at Dunmore', 'College Pretendball', guide_id=home)
        self.line(self.copy, 'Westbrook vs. Dunmore', 'General+', guide_id=copy, **kw)
        self.run_match()
        return self.guide(self.event)

    def test_a_copy_in_a_general_category_is_matched_and_says_why(self):
        (m,) = self.ids()
        self.assertEqual((m.channel_id, m.strength), (self.copy.id, SPORTS_MATCH_STRONG))
        self.assertIn('the event id its lineup gives it, which a channel in College Pretendball shares', m.reason)

    def test_the_id_is_read_from_the_tag_too(self):
        self.assertEqual(len(self.ids(copy='general.us', tags=json.dumps({'dsx-event-id': '401'}))), 1)

    def test_another_id_and_an_ordinary_guide_id_share_nothing(self):
        self.assertEqual(self.ids(copy='teamarr-event-402'), [])
        for e in ProviderLineupEntry.query:
            e.guide_id = 'general.us'
        db.session.commit()
        self.run_match(NOW + timedelta(minutes=5))
        self.assertEqual(self.guide(self.event), [])

    def test_an_id_left_from_an_earlier_day_matches_no_other_game(self):
        """The listing's own teams and time decide: this one is of two other teams."""
        for e in EPGEntry.query:
            e.title = 'Harborview State @ Metro Tech'
        db.session.commit()
        self.assertEqual(self.ids(), [])

    def test_a_replay_category_supplies_no_league(self):
        SportsLeagueCategory.query.update({'is_replay': True})
        db.session.commit()
        self.assertEqual(self.ids(), [])


if __name__ == '__main__':
    unittest.main()
