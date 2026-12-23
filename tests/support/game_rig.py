"""One game on several channels, for tests of what a recording or a play of it does when its
channel dies (dev/changelog/1793): a lone event channel listing the game near its start, and
a wider listing on other channels that started earlier, the shape of prod recording 88.

Shared by tests/test_game_failover.py and tests/test_recording_stream_copies.py. Made-up league
and teams; a throwaway temp SQLite database.
"""
import json
import unittest
from datetime import datetime, time, timedelta

from app import db, recorder
from app import connection_limits as connlim
from app.database import (GROUP_FAILOVER, REC_STATUS_IN_PROGRESS, Recording, RecordingEvent,
                          SportsEvent, SportsFollow, SportsLeague)
from tests.support.seed import stream_of as _pc_of
from tests.support.app import make_test_app
from tests.support.seed import make_account, make_channel, make_guide_match, make_recording

TITLE = 'PFL Racing'


class GameCase(unittest.TestCase):
    """One game: a lone event channel listing it near its start, and a wider listing on other
    channels that started earlier, the shape of prod recording 88."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'},
                               'recording': {'live_thumbnail': {'enabled': False}}})
        self.now = datetime.utcnow().replace(second=0, microsecond=0)
        self.race = self.now + timedelta(minutes=20)
        if self.race.time() == time.min:
            # A field event at exactly 00:00 UTC is TheSportsDB's placeholder for "no time yet"
            # (DESIGN-sports-data.md 7), so a run at 23:40 UTC would seed a race with no start.
            self.now -= timedelta(minutes=1)
            self.race -= timedelta(minutes=1)
        league = SportsLeague(tsdb_id=9101, name='Pretend Racing', sport='Motorsport', current_season='2099',
                              match_terms=json.dumps(['PFL']))
        db.session.add(league)
        db.session.flush()
        self.league = league
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
        self.event = SportsEvent(tsdb_id=8101, league_id=league.id, name='Pretend Grand Final Race 35',
                                 start_at=self.race, guide_start=self.race, local_date=self.race.date())
        self.other = SportsEvent(tsdb_id=8102, league_id=league.id, name='Pretend Sprint Race 34',
                                 start_at=self.race, guide_start=self.race, local_date=self.race.date())
        db.session.add_all([self.event, self.other])
        db.session.commit()
        self._n = 0
        connlim._holders.clear()
        self.addCleanup(connlim._holders.clear)
        self.lead_start = self.now + timedelta(minutes=15)
        self.wide_start = self.now - timedelta(minutes=40)

    def channel(self, name, score=None):
        self._n += 1
        ch = make_channel(make_account(f'Account {self._n}', max_connections=1), stream_id=700 + self._n,
                          name=name)
        ch.health_score = score
        db.session.flush()
        return ch

    def lists(self, channel, start, hours=1.0, event=None, **fields):
        make_guide_match(event or self.event, channel, start, hours=hours, title=TITLE, **fields)
        db.session.commit()

    def recording(self, channel, group=None):
        rec = make_recording(status=REC_STATUS_IN_PROGRESS, name='race', channel_id=channel.id,
                             group_id=group.id if group else None,
                             start_time=self.now - timedelta(minutes=5),
                             stop_time=self.now + timedelta(hours=2, minutes=40),
                             program_start_time=self.lead_start,
                             program_stop_time=self.lead_start + timedelta(hours=1),
                             program_title=TITLE, source_provider_channel_id=_pc_of(channel))
        db.session.commit()
        recorder._active[rec.id] = recorder.RecordingState(current_segment_num=1)
        self.addCleanup(recorder._active.pop, rec.id, None)
        self.assertTrue(connlim.try_acquire(channel.account_id, 'recording', rec.id))
        return rec.id

    def fail_over(self, rid, **kw):
        moved = recorder.failover_group_member(self.t.app, rid, 'dead-stream fast-fail', **kw)
        db.session.expire_all()
        return moved, db.session.get(Recording, rid)

    def moves(self, rid):
        return [json.loads(e.extra_data) for e in RecordingEvent.query.filter_by(
            recording_id=rid, event_type=GROUP_FAILOVER).order_by(RecordingEvent.id)]

    def supercars(self):
        """The event channel on its own listing, and three channels on the wider one."""
        lone = self.channel('Event 12')
        self.lists(lone, self.lead_start)
        wide = [self.channel('Sport 2', 80), self.channel('Sport 506', 60), self.channel('Fox 506', 40)]
        for ch in wide:
            self.lists(ch, self.wide_start, hours=3.5)
        return lone, wide
