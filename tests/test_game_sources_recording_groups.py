"""A channel group nobody records from never stands in for a game's channels (dev/docs/BUGS.md
2026-12-22 @ 11:59:46 AM, dev/changelog/2185).

On prod a group made from a game's 37 channels, with Recording off as every new group has, folded
every listing of the game into its one row, so the game's channel list, its pre-game check and its
failover came up empty and Record would have picked a group that cannot record. The search that
picks where a recording or a play is taken from folds only groups that record; the Search page
still folds every group.

Made-up league and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_game_sources_recording_groups
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_group, make_guide_match  # noqa: E402

from app import admission, auto_rules, db, recorder  # noqa: E402
from app.channel_search import (GRAIN_AIRINGS, GRAIN_CHANNELS, DimensionFilter, SearchContext,  # noqa: E402
                                SearchState, matching_group_rows, search)
from app.database import SportsEvent, SportsFollow, SportsLeague  # noqa: E402

TITLE = 'PFL Football'


class RecordingGroupFoldTests(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(admission.reset_for_tests)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        self.now = datetime.utcnow().replace(second=0, microsecond=0)
        self.start = self.now - timedelta(minutes=30)
        league = SportsLeague(tsdb_id=9101, name='Pretend League', sport='Pretend Ball',
                              current_season='2099', match_terms=json.dumps(['PFL']))
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
        self.event = SportsEvent(tsdb_id=7101, league_id=league.id,
                                 name='Ironvale Bears vs Harborview Gulls', home_team_id=101,
                                 away_team_id=102, home_name='Ironvale Bears',
                                 away_name='Harborview Gulls', start_at=self.start,
                                 guide_start=self.start, local_date=self.start.date())
        db.session.add(self.event)
        db.session.commit()
        self.channels = []
        for n, score in enumerate((90, 70, 50), start=1):
            ch = make_channel(make_account(f'Account {n}', max_connections=1), stream_id=600 + n,
                              name=f'Station {n}')
            ch.health_score = score
            self.channels.append(ch)
        db.session.flush()
        for ch in self.channels:
            make_guide_match(self.event, ch, self.start, title=TITLE)
        db.session.commit()

    def _group(self, recording):
        return make_group('Game channels', members=self.channels, recording=recording)

    def _found(self):
        db.session.expire_all()
        return auto_rules.game_sources(self.event.id, self.now)

    def test_a_group_with_recording_off_leaves_the_game_its_channels(self):
        self._group(recording=False)
        found = self._found()
        self.assertEqual(found.pick.kind, auto_rules.PICK_LIVE)
        self.assertIsNone(found.pick.showing.group_id)
        self.assertEqual(found.pick.showing.channel_id, self.channels[0].id)
        listed = recorder.event_failover_channels(self.event, now=self.now)
        self.assertEqual([c.id for c in listed.channels], [c.id for c in self.channels])

    def test_a_group_that_records_still_stands_for_its_channels(self):
        group = self._group(recording=True)
        found = self._found()
        self.assertEqual(found.pick.showing.group_id, group.id)

    def test_the_search_page_still_folds_a_group_with_recording_off(self):
        """The Programs search page keeps folding every group; only a search that picks where to
        record from leaves a health-check group out."""
        group = self._group(recording=False)
        state = SearchState(grain=GRAIN_AIRINGS,
                            filters=(DimensionFilter('event', (str(self.event.tsdb_id),)),))
        page = search(state, SearchContext.build())
        self.assertEqual(len(page.rows), 1)
        self.assertEqual(list(page.airing_group_ids.values()), [(group.id,)])
        picked = search(state, SearchContext.build().for_recording())
        self.assertEqual(len(picked.rows), 3)
        self.assertEqual(picked.airing_group_ids, {})

    def test_a_channels_search_for_recording_offers_no_group_that_records_nothing(self):
        """An IPTV output category a search fills plays what it holds, so a group with Recording
        off is no row of it and its channels are rows of their own."""
        group = self._group(recording=False)
        state = SearchState(grain=GRAIN_CHANNELS, q='Station')
        self.assertEqual([gid for gid, _name in matching_group_rows(state, SearchContext.build())],
                         [group.id])
        self.assertEqual(matching_group_rows(state, SearchContext.build().for_recording()), [])


if __name__ == '__main__':
    unittest.main()
