"""The rig the game check tests build on (tests/test_game_check.py,
tests/test_game_check_accounts_at_once.py): one made-up game two hours out, channels that list
it, a recording of it, and a stand-in for the single channel test.

run_channel_test is replaced by a stand-in that writes the ChannelTest a real check would leave,
so the tests exercise the walk, the stops, the events and the move, not ffmpeg. A pass tests on
every account at once (dev/changelog/2426), so the stand-ins end in the order they began, each
once the rest of the pass has settled (fakes.TurnsInOrder), and an account's rest runs on a
clock that takes no real time (fakes.FakeTime).
"""
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

from tests.support.app import make_test_app
from tests.support.fakes import FakeTime, TurnsInOrder
from tests.support.seed import (make_account, make_channel, make_channel_test,
                                make_guide_match, make_recording)
from tests.support.seed import stream_of as _pc_of

from app import channel_tester, db, game_check
from app import scheduler as sched
from app.database import (PRE_CHECK_FAILED, PRE_CHECK_PASSED, PRE_CHECK_SKIPPED,
                          REC_STATUS_SCHEDULED, Recording, RecordingEvent, SportsEvent,
                          SportsFollow, SportsLeague)

TITLE = 'PFL Racing'


class GameRig(unittest.TestCase):
    """One game two hours out: a lone event channel listing it at its start (the recording's
    channel), and a wider listing on other channels, the shape of prod recording 88."""

    lead = timedelta(hours=2)
    game_check = {}
    wait = 0
    check_games = 'recorded'   # every league's answer (sports_times.check_games)

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.addCleanup(self._reset_tester)
        self.t.sandbox_config({
            'display': {'timezone': 'America/New_York', 'time_format': '12h'},
            'recording': {'live_thumbnail': {'enabled': False}},
            # worst case = (1+0)*1 + 0*0 + 1 + 60 = 62 s, plus a 5 s margin
            'channel_testing': {'connect_retries': 0, 'connect_timeout_seconds': 1,
                                'connect_retry_delay_seconds': 0, 'test_duration_seconds': 1,
                                'wait_between_channels_seconds': self.wait,
                                'pre_check': {'min_margin_seconds': 5, 'retry_minutes': 5},
                                'game_check': dict(self.game_check)},
            'sports_data': {'game_times': {'check_games': self.check_games}}})
        self.now = datetime.utcnow().replace(second=0, microsecond=0)
        self.race = self.now + self.lead
        league = SportsLeague(tsdb_id=9201, name='Pretend Racing', sport='Motorsport',
                              current_season='2099', match_terms=json.dumps(['PFL']))
        db.session.add(league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=league.id, team_tsdb_id=0, rule_id=0))
        self.event = SportsEvent(tsdb_id=8201, league_id=league.id, name='Pretend Grand Final Race 35',
                                 start_at=self.race, guide_start=self.race, local_date=self.race.date())
        db.session.add(self.event)
        db.session.commit()
        self._n = 0
        self.verdicts = {}
        self.formats = {}          # channel id -> (resolution, fps) a check measures
        self.checked = []
        self.rescheduled = []
        self.gate = TurnsInOrder()
        # An account's rest between its checks takes no real time and can be read.
        self.clock = FakeTime()
        patcher = mock.patch.object(channel_tester, 'AccountWorkers', self.clock.workers)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _reset_tester(self):
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()

    def channel(self, name, score=None, account=None, **kw):
        self._n += 1
        account = account or make_account(f'Account {self._n}', max_connections=1)
        ch = make_channel(account, stream_id=900 + self._n, name=name, **kw)
        ch.health_score = score
        db.session.flush()
        return ch

    def lists(self, channel, start, hours=1.0):
        make_guide_match(self.event, channel, start, hours=hours, title=TITLE)
        db.session.commit()

    def supercars(self, wide_scores=(80, 60, 40)):
        lone = self.channel('Event 12')
        self.lists(lone, self.race)
        wide = [self.channel(f'Sport {i}', score) for i, score in enumerate(wide_scores, 1)]
        for ch in wide:
            self.lists(ch, self.race - timedelta(minutes=30), hours=3.5)
        return lone, wide

    def recording(self, channel, group=None):
        start = self.race - timedelta(minutes=5)
        rec = make_recording(status=REC_STATUS_SCHEDULED, name='race', channel_id=channel.id,
                             group_id=group.id if group else None, url=channel.stream_url,
                             start_time=start, stop_time=self.race + timedelta(hours=3),
                             program_start_time=self.race,
                             program_stop_time=self.race + timedelta(hours=1),
                             program_title=TITLE, source_provider_channel_id=_pc_of(channel))
        db.session.commit()
        return rec.id

    def _fake_test(self, app, channel_id, *a, **kw):
        """run_channel_test's stand-in: the ChannelTest a real check leaves, or None when the
        verdict says the account had no connection free."""
        self.checked.append(channel_id)
        verdict = self.verdicts.get(channel_id, 'COMPLETED')
        if verdict is None:
            return None
        # A pass tests on every account at once (dev/changelog/2426): the stand-ins end in
        # the order they began, each once the rest of the pass has settled.
        with self.gate.turn(), app.app_context():
            from app.database import Channel
            res, fps = self.formats.get(channel_id, (None, None))
            t = make_channel_test(db.session.get(Channel, channel_id), all_null=False, status=verdict,
                                  error_detail='no data received' if verdict == 'FAILED' else None,
                                  resolution=res, fps=fps,
                                  test_started_at=datetime.utcnow(), test_ended_at=datetime.utcnow())
            db.session.commit()
            return t.id

    def run_check(self, rid):
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test), \
             mock.patch.object(sched, 'reschedule_game_check',
                               side_effect=lambda r, at: self.rescheduled.append((r, at))):
            channel_tester.run_game_check(self.t.app, rid)
        db.session.expire_all()
        return db.session.get(Recording, rid)

    def events(self, rid, event_type):
        return RecordingEvent.query.filter_by(recording_id=rid, event_type=event_type).all()


class LeaguePlanRig(GameRig):
    """A league that chooses its own profile and numbers for its check before a game."""

    LEAGUE = 9201

    def own(self, **changes):
        from app import sports_times
        sports_times.set_league(self.LEAGUE, changes)

    def profile(self, name='Quick', duration=5, wait=2):
        from app.database import HealthCheckProfile
        p = HealthCheckProfile(name=name, test_duration_seconds=duration, wait_between_channels_seconds=wait)
        db.session.add(p)
        db.session.commit()
        return p.id

    def run_seeing(self, rid):
        """run_check, keeping the settings each test ran on."""
        self.settings_seen = []

        def fake(app, channel_id, *a, **kw):
            self.settings_seen.append(kw.get('settings'))
            return self._fake_test(app, channel_id)

        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake), \
                mock.patch.object(sched, 'reschedule_game_check',
                                  side_effect=lambda r, at: self.rescheduled.append((r, at))):
            channel_tester.run_game_check(self.t.app, rid)
        db.session.expire_all()

    def detail(self, rid):
        ev = RecordingEvent.query.filter(RecordingEvent.recording_id == rid, RecordingEvent.event_type.in_(
            [PRE_CHECK_PASSED, PRE_CHECK_FAILED, PRE_CHECK_SKIPPED])).one()
        return ev.detail


class OwnPlanRig(GameRig):
    """A person's health check of the game on a plan of their own (dev/changelog/1835)."""

    def wide(self, n, account_pairs=False):
        """`n` channels carrying the game, each on its own account (two to an account with
        `account_pairs`), healthiest first."""
        out, acct = [], None
        for i in range(n):
            if account_pairs and i % 2:
                ch = self.channel(f'Sport {i + 1}', 90 - i, account=acct)
            else:
                ch = self.channel(f'Sport {i + 1}', 90 - i)
                acct = ch.account
            self.lists(ch, self.race - timedelta(minutes=30), hours=3.5)
            out.append(ch)
        return out

    def start(self, **data):
        plan, why = game_check.plan_from(data)
        self.assertIsNone(why)
        seen = []

        def fake(app, channel_id, *a, **kw):
            seen.append(kw.get('settings'))
            return self._fake_test(app, channel_id)

        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=fake):
            self.assertIsNone(channel_tester.start_game_check(self.t.app, self.event.id, wait=True, plan=plan))
        db.session.expire_all()
        self.settings_seen = seen
        return game_check.last_pass(db.session.get(SportsEvent, self.event.id))['summary']
