"""A channel group made from a game's channels, and a delete date on every channel group
(dev/changelog/1839, mockup 73).

GET /api/sports/events/<id>/group is what Make a channel group opens the New channel group flow on:
the channels carrying the game (sports_match.carrying_channel_ids(), the count the league page leads
with), healthiest first, a name, the explainer in the sport's word and when the game ends. The flow's
create (POST /api/channel-tests/on-demand) and its add (POST /api/channel-groups/<id>/members) carry
the game for the group's timeline, and the create a delete date. ChannelGroup.delete_at is written
only by channel_groups.set_delete_at(); channel_groups.delete_due_groups() deletes a group whose date
has come, waits for its running check or a capture from it, and keeps one a scheduled recording needs,
with one alert. Made-up leagues, teams and channels; throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_game_group
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import (  # noqa: E402
    make_account, make_channel, make_group, make_guide_match, make_recording,
)
from tests.support.seed import one_stream  # noqa: E402

from app import db  # noqa: E402
from app.channel_groups import (  # noqa: E402
    DELETE_CLEAR, DELETE_HELD, DELETE_WAIT_CHECK, DELETE_WAIT_RECORDING,
    delete_alert_source, delete_due_groups, delete_status, parse_delete_at, set_delete_at,
)
from app.alerts import GROUP_DELETE_HELD as DELETE_HELD_ALERT  # noqa: E402
from app.database import (  # noqa: E402
    Alert, ChannelEvent, ChannelGroup, ChannelGroupEvent, OnDemandTestJob, SportsEvent, SportsLeague,
    CHANNEL_UNGROUPED, GROUP_DELETE_AT_SET, GROUP_DELETE_KEPT, GROUP_GAME_CHANNELS, OD_JOB_STATUS_RUNNING,
    REC_STATUS_COMPLETED, REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED,
)


def iso_z(dt):
    return dt.isoformat() + 'Z'


class Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        self.client = self.t.app.test_client()
        self.now = datetime.utcnow().replace(microsecond=0)
        self.kickoff = self.now + timedelta(hours=3)
        self.account = make_account()
        self.n = 0
        db.session.commit()

    def league(self, sport='Ice Hockey', name='Pretend Hockey League'):
        lg = SportsLeague(tsdb_id=9000 + self.n, name=name, sport=sport, match_terms=json.dumps([name]))
        db.session.add(lg)
        db.session.flush()
        return lg

    def game(self, league, matchup=True):
        self.n += 1
        e = SportsEvent(tsdb_id=7000 + self.n, league_id=league.id, name=f'Game {self.n}',
                        home_team_id=1 if matchup else 0, away_team_id=2 if matchup else 0,
                        home_name='Ironvale Bears', away_name='Harborview Gulls', start_at=self.kickoff,
                        local_date=self.kickoff.date(), guide_start=self.kickoff)
        db.session.add(e)
        db.session.flush()
        return e

    def channel(self, health=None):
        self.n += 1
        ch = make_channel(self.account, name=f'PHL {self.n}')
        ch.health_score = health
        db.session.flush()
        return ch


class GroupOfferTests(Case):
    """GET /api/sports/events/<id>/group: the channels carrying the game, by health, and what the
    flow starts on."""

    def test_offers_the_carrying_channels_healthiest_first(self):
        lg = self.league()
        ev = self.game(lg)
        low, high, none = self.channel(40), self.channel(90), self.channel(None)
        for ch, hours in ((low, 3.0), (high, 3.5), (none, 3.0)):
            make_guide_match(ev, ch, start=self.kickoff, hours=hours)
        replay, weak = self.channel(99), self.channel(99)
        make_guide_match(ev, replay, start=self.kickoff, airing='replay')
        make_guide_match(ev, weak, start=self.kickoff, strength='weak')
        db.session.commit()
        r = self.client.get(f'/api/sports/events/{ev.id}/group')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        d = r.get_json()
        self.assertEqual([c['channel_id'] for c in d['channels']], [high.id, low.id, none.id],
                         'only the carrying channels, the healthiest first and an unscored one last')
        self.assertEqual([c['health'] for c in d['channels']], [90, 40, None])
        self.assertEqual(d['end'], (self.kickoff + timedelta(hours=3.5)).isoformat(),
                         'the delete date starts at the latest end among the carrying listings')
        self.assertTrue(d['name'].startswith('Harborview Gulls at Ironvale Bears - '), d['name'])
        self.assertIn("You don't need to create a group to perform a one-off check, record, or stream this game.",
                      d['why'])
        self.assertIn('<template id="cc-schedule-fields">', d['check']['schedule_fields'])
        self.assertIn('profiles', d['check'])

    def test_names_the_streams_the_league_page_counts(self):
        """dev/docs/BUGS.md 2026-12-04 @ 09:05:08 AM: the group takes every account's copy of a
        stream and the league page counts the stream once, so the flow is told both numbers."""
        ev = self.game(self.league())
        a, b, c = self.channel(70), self.channel(60), self.channel(50)
        one_stream(a, b)
        for ch in (a, b, c):
            make_guide_match(ev, ch, start=self.kickoff)
        db.session.commit()
        d = self.client.get(f'/api/sports/events/{ev.id}/group').get_json()
        self.assertEqual((len(d['channels']), d['streams']), (3, 2))

    def test_the_word_is_the_sports(self):
        lg = self.league(sport='Motorsport', name='Pretend Racing Series')
        ev = self.game(lg, matchup=False)
        make_guide_match(ev, self.channel(70), start=self.kickoff)
        db.session.commit()
        d = self.client.get(f'/api/sports/events/{ev.id}/group').get_json()
        self.assertNotIn(' game', d['why'])
        self.assertEqual(d['one'], 'race')

    def test_nothing_carrying_is_a_409_with_why(self):
        ev = self.game(self.league())
        make_guide_match(ev, self.channel(70), start=self.kickoff, airing='replay')
        db.session.commit()
        r = self.client.get(f'/api/sports/events/{ev.id}/group')
        self.assertEqual(r.status_code, 409)
        self.assertIn('Nothing carries this game live', r.get_json()['error'])
        self.assertEqual(self.client.get('/api/sports/events/999999/group').status_code, 404)


class CreateFromGameTests(Case):
    """The flow's create and add carry the game, and the create its delete date."""

    def setUp(self):
        super().setUp()
        self.lg = self.league()
        self.ev = self.game(self.lg)
        self.a, self.b = self.channel(80), self.channel(60)
        db.session.commit()

    def post_create(self, **extra):
        body = {'action': 'queue', 'group_name': 'Gulls at Bears', 'channel_ids': [self.a.id, self.b.id],
                'event_id': self.ev.id, **extra}
        return self.client.post('/api/channel-tests/on-demand', json=body)

    def test_create_stores_the_delete_date_and_the_game(self):
        when = self.now + timedelta(hours=7)
        r = self.post_create(delete_at=iso_z(when))
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        g = db.session.get(ChannelGroup, r.get_json()['group_id'])
        self.assertEqual(g.delete_at, when)
        kinds = {e.event_type: e.detail for e in ChannelGroupEvent.query.filter_by(group_id=g.id)}
        self.assertIn('Made from the 2 channels carrying Harborview Gulls at Ironvale Bears', kinds[GROUP_GAME_CHANNELS])
        self.assertIn('Pretend Hockey League', kinds[GROUP_GAME_CHANNELS])
        self.assertIn('Set to be deleted', kinds[GROUP_DELETE_AT_SET])

    def test_create_without_a_delete_date_stores_none(self):
        r = self.post_create()
        g = db.session.get(ChannelGroup, r.get_json()['group_id'])
        self.assertIsNone(g.delete_at)
        self.assertEqual(ChannelGroupEvent.query.filter_by(group_id=g.id, event_type=GROUP_DELETE_AT_SET).count(), 0)

    def test_a_past_date_or_a_missing_game_makes_nothing(self):
        r = self.post_create(delete_at=iso_z(self.now - timedelta(minutes=1)))
        self.assertEqual(r.status_code, 400)
        self.assertIn('already passed', r.get_json()['error'])
        r = self.post_create(event_id=999999)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(ChannelGroup.query.filter_by(name='Gulls at Bears').count(), 0)

    def test_add_to_an_existing_group_names_the_game(self):
        g = make_group(name='PHL usual', members=[self.a], in_guide=False, recording=False)
        db.session.commit()
        r = self.client.post(f'/api/channel-groups/{g.id}/members',
                             json={'channel_ids': [self.a.id, self.b.id], 'event_id': self.ev.id, 'force': True})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        ev = ChannelGroupEvent.query.filter_by(group_id=g.id, event_type=GROUP_GAME_CHANNELS).one()
        self.assertIn('Added 1 channel carrying', ev.detail, 'counts only the channels that joined')

    def test_the_groups_list_api_carries_the_delete_date(self):
        g = make_group(name='Dated', members=[self.a], in_guide=False, recording=False)
        g.delete_at = self.now + timedelta(days=1)
        db.session.commit()
        rows = {x['id']: x for x in self.client.get('/api/channel-groups').get_json()['groups']}
        self.assertEqual(rows[g.id]['delete_at'], g.delete_at.isoformat())


class SetDeleteAtTests(Case):
    """POST /api/channel-groups/<id>/delete-at, the one route that sets, moves or clears it."""

    def setUp(self):
        super().setUp()
        self.g = make_group(name='Dated', members=[self.channel(50)], in_guide=False, recording=False)
        db.session.commit()

    def post(self, value):
        return self.client.post(f'/api/channel-groups/{self.g.id}/delete-at', json={'delete_at': value})

    def test_set_move_and_clear_each_leave_one_event(self):
        first, second = self.now + timedelta(hours=2), self.now + timedelta(hours=5)
        self.assertEqual(self.post(iso_z(first)).status_code, 200)
        self.assertEqual(self.post(iso_z(second)).status_code, 200)
        r = self.post(iso_z(second))
        self.assertFalse(r.get_json()['changed'], 'the same date again is not a change')
        self.assertEqual(self.post(None).status_code, 200)
        db.session.expire_all()
        self.assertIsNone(db.session.get(ChannelGroup, self.g.id).delete_at)
        details = [e.detail for e in ChannelGroupEvent.query.filter_by(group_id=self.g.id, event_type=GROUP_DELETE_AT_SET)
                   .order_by(ChannelGroupEvent.id)]
        self.assertEqual(len(details), 3, details)
        self.assertIn('(it was', details[1])
        self.assertIn('cleared', details[2])

    def test_refuses_a_past_time_and_the_system_group(self):
        self.assertEqual(self.post(iso_z(self.now - timedelta(hours=1))).status_code, 400)
        self.assertEqual(self.post('soon').status_code, 400)
        self.assertEqual(self.client.post(f'/api/channel-groups/{self.g.id}/delete-at', json={}).status_code, 400)
        system = make_group(name='System', in_guide=False, is_system=True)
        db.session.commit()
        r = self.client.post(f'/api/channel-groups/{system.id}/delete-at', json={'delete_at': iso_z(self.now + timedelta(hours=1))})
        self.assertEqual(r.status_code, 400)

    def test_a_change_takes_down_a_kept_alert(self):
        self.g.delete_at = self.now - timedelta(hours=1)
        db.session.add(Alert(alert_type=DELETE_HELD_ALERT, severity='WARN', title='kept',
                             source=delete_alert_source(self.g.id)))
        db.session.commit()
        self.post(None)
        db.session.expire_all()
        self.assertIsNotNone(Alert.query.filter_by(source=delete_alert_source(self.g.id)).one().dismissed_at)

    def test_parse(self):
        self.assertEqual(parse_delete_at(None, self.now), (None, ''))
        self.assertEqual(parse_delete_at('', self.now), (None, ''))
        when, why = parse_delete_at('2999-01-02T03:04:05.678Z', self.now)
        self.assertEqual((when, why), (datetime(2999, 1, 2, 3, 4, 5), ''))
        self.assertTrue(parse_delete_at(12, self.now)[1])


class DeleteSweepTests(Case):
    """channel_groups.delete_due_groups(): deletes a due group through the one delete path, waits for
    a check or a capture, keeps one a scheduled recording needs and says so once."""

    def setUp(self):
        super().setUp()
        self.ch = self.channel(50)
        self.g = make_group(name='Due', members=[self.ch], in_guide=False, recording=False)
        self.g.delete_at = self.now - timedelta(minutes=1)
        db.session.commit()
        self.gid = self.g.id

    def sweep(self):
        out = delete_due_groups(datetime.utcnow())
        db.session.expire_all()
        return out

    def test_a_due_group_and_its_check_are_deleted(self):
        job_id = self.g.check.id
        out = self.sweep()
        self.assertEqual(out[DELETE_CLEAR], [self.gid])
        self.assertIsNone(db.session.get(ChannelGroup, self.gid))
        self.assertIsNone(db.session.get(OnDemandTestJob, job_id))
        ev = ChannelEvent.query.filter_by(channel_id=self.ch.id, event_type=CHANNEL_UNGROUPED).one()
        self.assertIn('deleted on its delete date', ev.detail)

    def test_a_date_still_ahead_and_no_date_are_left_alone(self):
        later = make_group(name='Later', members=[self.ch], in_guide=False, recording=False)
        later.delete_at = self.now + timedelta(hours=1)
        never = make_group(name='Never', members=[self.ch], in_guide=False, recording=False)
        db.session.commit()
        self.sweep()
        self.assertIsNotNone(db.session.get(ChannelGroup, later.id))
        self.assertIsNotNone(db.session.get(ChannelGroup, never.id))

    def test_waits_for_its_running_check(self):
        self.g.check.status = OD_JOB_STATUS_RUNNING
        db.session.commit()
        self.assertEqual(self.sweep()[DELETE_WAIT_CHECK], [self.gid])
        self.assertIsNotNone(db.session.get(ChannelGroup, self.gid))

    def test_waits_for_a_capture_from_it(self):
        make_recording(status=REC_STATUS_IN_PROGRESS, group_id=self.gid)
        db.session.commit()
        self.assertEqual(self.sweep()[DELETE_WAIT_RECORDING], [self.gid])
        self.assertIsNotNone(db.session.get(ChannelGroup, self.gid))
        self.assertEqual(Alert.query.filter_by(alert_type=DELETE_HELD_ALERT).count(), 0, 'a wait raises no alert')

    def test_keeps_a_group_a_scheduled_recording_needs_and_alerts_once(self):
        rec = make_recording(status=REC_STATUS_SCHEDULED, group_id=self.gid, name='Big Final',
                             start_time=self.now + timedelta(days=2), stop_time=self.now + timedelta(days=2, hours=3))
        db.session.commit()
        self.assertEqual(self.sweep()[DELETE_HELD], [self.gid])
        self.sweep()
        self.assertIsNotNone(db.session.get(ChannelGroup, self.gid))
        self.assertEqual(db.session.get(type(rec), rec.id).status, REC_STATUS_SCHEDULED, 'nothing is cancelled')
        alerts = Alert.query.filter_by(alert_type=DELETE_HELD_ALERT, source=delete_alert_source(self.gid)).all()
        self.assertEqual(len(alerts), 1, 'one alert, not one per pass')
        self.assertIn('Big Final', alerts[0].body)
        status = delete_status(db.session.get(ChannelGroup, self.gid), datetime.utcnow())
        self.assertEqual(status['state'], DELETE_HELD)
        self.assertEqual(status['recording']['name'], 'Big Final')
        self.assertEqual(ChannelGroupEvent.query.filter_by(group_id=self.gid, event_type=GROUP_DELETE_KEPT).count(), 1)
        # The recording runs and finishes: the group stays kept, since only a person decides.
        r = db.session.get(type(rec), rec.id)
        r.status = REC_STATUS_IN_PROGRESS
        db.session.commit()
        self.assertEqual(self.sweep()[DELETE_HELD], [self.gid])
        db.session.get(type(rec), rec.id).status = REC_STATUS_COMPLETED
        db.session.commit()
        self.assertEqual(self.sweep()[DELETE_HELD], [self.gid])
        self.assertIsNotNone(db.session.get(ChannelGroup, self.gid))
        self.assertEqual(delete_status(db.session.get(ChannelGroup, self.gid), datetime.utcnow())['recording']['name'],
                         'Big Final', 'the kept group still names what kept it')

    def test_a_dismissed_kept_alert_is_not_raised_again(self):
        make_recording(status=REC_STATUS_SCHEDULED, group_id=self.gid, start_time=self.now + timedelta(days=2),
                       stop_time=self.now + timedelta(days=2, hours=3))
        db.session.commit()
        self.sweep()
        row = Alert.query.filter_by(alert_type=DELETE_HELD_ALERT).one()
        row.dismissed_at = datetime.utcnow()
        db.session.commit()
        self.sweep()
        self.sweep()
        self.assertEqual(Alert.query.filter_by(alert_type=DELETE_HELD_ALERT).count(), 1)

    def test_moving_the_date_ends_the_keep(self):
        """A person's new date is their answer: the group is no longer kept for the old one, and
        when the new one comes with nothing scheduled, it is deleted."""
        rec = make_recording(status=REC_STATUS_SCHEDULED, group_id=self.gid, start_time=self.now + timedelta(days=2),
                             stop_time=self.now + timedelta(days=2, hours=3))
        db.session.commit()
        self.sweep()
        db.session.delete(db.session.get(type(rec), rec.id))
        g = db.session.get(ChannelGroup, self.gid)
        set_delete_at(g, datetime.utcnow() + timedelta(seconds=1))
        db.session.commit()
        later = datetime.utcnow() + timedelta(seconds=5)
        self.assertEqual(delete_due_groups(later)[DELETE_CLEAR], [self.gid])
        db.session.expire_all()
        self.assertIsNone(db.session.get(ChannelGroup, self.gid))

    def test_a_failing_delete_is_alerted_once_and_does_not_stop_the_rest(self):
        other = make_group(name='Also due', members=[self.ch], in_guide=False, recording=False)
        other.delete_at = self.now - timedelta(seconds=30)
        db.session.commit()
        from app.routes import channel_groups as routes
        real = routes.dissolve_group

        def flaky(group_id, **kw):
            if group_id == self.gid:
                raise OSError('disk went away')
            return real(group_id, **kw)
        with mock.patch.object(routes, 'dissolve_group', flaky):
            out = self.sweep()
            self.sweep()
        self.assertEqual(out['failed'], [self.gid])
        self.assertIsNone(db.session.get(ChannelGroup, other.id), 'the group after it is still deleted')
        self.assertIsNotNone(db.session.get(ChannelGroup, self.gid))
        alerts = Alert.query.filter_by(alert_type='GROUP_DELETE_FAILED', source=delete_alert_source(self.gid)).all()
        self.assertEqual(len(alerts), 1, 'one alert, not one per pass')
        self.assertIn('disk went away', alerts[0].body)

    def test_the_system_group_is_never_deleted(self):
        system = make_group(name='System', in_guide=False, is_system=True)
        system.delete_at = self.now - timedelta(minutes=5)
        db.session.commit()
        self.sweep()
        self.assertIsNotNone(db.session.get(ChannelGroup, system.id))


class SurfacesTests(Case):
    """The group page and the Groups list say a group has a delete date."""

    def test_group_page_and_list_carry_it(self):
        g = make_group(name='Dated', members=[self.channel(50)], in_guide=False, recording=False)
        set_delete_at(g, self.now + timedelta(days=1))
        db.session.commit()
        page = self.client.get(f'/channel-groups/{g.id}').get_data(as_text=True)
        self.assertIn('id="gd-delete-banner"', page)
        self.assertIn('"state": "set"', page)
        lst = self.client.get('/channel-groups').get_data(as_text=True)
        self.assertIn('Deletes ', lst)

    def test_no_date_says_nothing(self):
        g = make_group(name='Plain', members=[self.channel(50)], in_guide=False, recording=False)
        db.session.commit()
        page = self.client.get(f'/channel-groups/{g.id}').get_data(as_text=True)
        self.assertIn('deleteStatus: null', page)
        self.assertNotIn('Deletes ', self.client.get('/channel-groups').get_data(as_text=True))

    def test_the_group_page_script_draws_every_state_and_saves_through_the_route(self):
        """group-detail.js has no jsdom harness, so it is read as source: its banner names every
        state delete_status() can give, and the Settings tab writes the date only through
        /delete-at (dev/changelog/1969)."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'static', 'js', 'group-detail.js'), encoding='utf-8') as fh:
            src = fh.read()
        body = src[src.index('function renderDeleteBanner'):src.index('function renderBanners')]
        for state in ('set', DELETE_WAIT_RECORDING, DELETE_WAIT_CHECK, DELETE_HELD, DELETE_CLEAR):
            self.assertIn(f"ds.state === '{state}'", body, state)
        self.assertIn("api('delete-at')", src[src.index('function saveDelete'):])
        self.assertIn("case 'keep-group':", src)

    def test_the_sweep_is_scheduled_only_while_a_group_has_a_date(self):
        from app import scheduler
        fake = mock.MagicMock()
        fake.get_job.return_value = None
        with mock.patch.object(scheduler, '_scheduler', fake), mock.patch.object(scheduler, '_app', self.t.app):
            scheduler.schedule_group_deletes()
            fake.add_job.assert_not_called()
            g = make_group(name='Dated', members=[self.channel(50)], in_guide=False, recording=False)
            g.delete_at = self.now + timedelta(hours=1)
            db.session.commit()
            scheduler.schedule_group_deletes()
            self.assertEqual(fake.add_job.call_args.kwargs['id'], scheduler.GROUP_DELETE_SWEEP_JOB_ID)


if __name__ == '__main__':
    unittest.main()
