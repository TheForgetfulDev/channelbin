"""The default health check profile, and a profile that skips channels already checked
(app/channel_tester.py, app/check_skip.py, dev/changelog/2276, 2277, 2278).

A check that names no profile runs on channel_testing.default_profile_id's, whose blank fields
use the numbers in Settings; a check that names one keeps it, and a deleted default is the numbers
again. A profile's skip leaves already checked channels out of a run of a whole list, never out of
channels a person named, a check before a recording or a check that stops at enough working ones,
and a run left with nothing to test is a finished run that says so. No dev/docs/BUGS.md entry: features.

  python3 -m unittest tests.test_default_health_check_profile
"""
import sqlite3
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from app import channel_tester, check_line, check_skip, db, game_check, scheduler
from app.config import load_config
from app.database import HealthCheckProfile, OnDemandTestJob
from tests.support import seed
from tests.support.app import make_test_app
from tests.support.fakes import patched_run_start
from tests.test_game_check import OwnPlanTests, _Game

NUMBERS = {'test_duration_seconds': 30, 'wait_between_channels_seconds': 20, 'connect_retries': 2,
           'connect_timeout_seconds': 15, 'connect_retry_delay_seconds': 10, 'screenshots_enabled': True}


def make_profile(name='Quick check', **kw):
    p = HealthCheckProfile(name=name, **kw)
    db.session.add(p)
    db.session.commit()
    return p


def checked(channel, hours, status='COMPLETED'):
    at = datetime.utcnow() - timedelta(hours=hours)
    seed.make_channel_test(channel, all_null=False, status=status, test_started_at=at, test_ended_at=at)
    db.session.commit()


class _Base(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.client = self.t.client

    def default(self, profile, **ct):
        self.t.sandbox_config({'channel_testing': {**NUMBERS, **ct, 'default_profile_id': profile and profile.id}})
        self.ct = load_config()['channel_testing']
        return self.ct


class DefaultProfileTests(_Base):
    def test_a_check_that_names_none_runs_on_the_default_and_its_blanks_on_the_numbers(self):
        ct = self.default(make_profile(test_duration_seconds=5, screenshots_enabled=False))
        got = channel_tester.resolve_health_check_settings(ct, None)
        self.assertEqual(got, {**NUMBERS, 'test_duration_seconds': 5, 'screenshots_enabled': False})

    def test_a_check_with_its_own_profile_keeps_it(self):
        own = make_profile('Long', test_duration_seconds=90)
        ct = self.default(make_profile(test_duration_seconds=5, connect_retries=0))
        got = channel_tester.resolve_health_check_settings(ct, own)
        self.assertEqual((got['test_duration_seconds'], got['connect_retries']), (90, 2),
                         "a blank field of its own profile is the number, never the default profile's")

    def test_a_deleted_default_is_the_numbers_again(self):
        ct = self.default(SimpleNamespace(id=999))
        self.assertEqual(channel_tester.resolve_health_check_settings(ct, None), NUMBERS)

    def test_the_check_before_a_recording_budgets_for_the_default(self):
        ct = self.default(make_profile(test_duration_seconds=300))
        self.assertEqual(channel_tester._pre_check_budget(ct)[0],
                         channel_tester._pre_check_budget({**ct, 'default_profile_id': None})[0] + 270)

    def test_one_page_reads_the_default_once(self):
        ct = self.default(make_profile(test_duration_seconds=5))
        with self.t.app.test_request_context():
            with mock.patch.object(db.session, 'get', wraps=db.session.get) as got:
                for _ in range(20):
                    channel_tester.resolve_health_check_settings(ct, None)
        self.assertEqual(got.call_count, 1)

    def test_settings_saves_it_and_refuses_one_that_does_not_exist(self):
        p = make_profile()
        r = self.save(p.id)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(load_config()['channel_testing']['default_profile_id'], p.id)
        self.assertEqual(self.save(p.id + 40).status_code, 400)
        page = self.client.get('/settings').get_data(as_text=True)
        self.assertIn(f'<option value="{p.id}" selected>Quick check</option>', page)
        self.assertIn('The default (Quick check)', page, 'the game check row says what no profile means')
        self.assertEqual(self.save('').status_code, 200)
        self.assertIsNone(load_config()['channel_testing']['default_profile_id'])

    def save(self, value):
        return self.client.post('/api/settings/field', json={'path': 'channel_testing.default_profile_id', 'value': value})

    def test_deleting_it_clears_the_setting(self):
        p = make_profile()
        self.default(p)
        self.assertEqual(self.client.delete(f'/api/health-check-profiles/{p.id}').status_code, 200)
        self.assertIsNone(load_config()['channel_testing']['default_profile_id'],
                          'an id left there would name the next profile made with it')

    def test_the_profiles_page_marks_it_and_its_card_still_says_the_numbers(self):
        p = make_profile(test_duration_seconds=5)
        self.default(p)
        page = self.client.get('/health-check-profiles').get_data(as_text=True)
        self.assertIn('>Default</span>', page)
        self.assertIn('A check that names no profile runs on Quick check, the default', page)
        self.assertRegex(page, r'Test duration</span><span class="sv">30s')

    def test_the_picker_names_the_default_and_carries_its_skip(self):
        ct = self.default(make_profile(test_duration_seconds=5, skip_checked=24))
        got = channel_tester.health_check_profile_payload(ct, HealthCheckProfile.query.all())
        none = got['profiles'][0]
        self.assertEqual((none['id'], none['name']), (None, 'The default (Quick check)'))
        self.assertEqual((none['skip_checked'], none['skip_words']), (24, 'checked in the last 24 hours'))
        self.assertNotIn('test_duration_seconds', none['from_default'])
        self.assertEqual(got['defaults'], NUMBERS)


class GamePlanTests(_Base):
    """A game's check keeps a profile chosen for games, or by its league; else the default."""

    def plan(self, game=None, league=None):
        cfg = load_config()
        cfg['channel_testing']['game_check'] = {**cfg['channel_testing']['game_check'], 'profile_id': game}
        rule = SimpleNamespace(check_plan=None, check_profile=league)
        return game_check.league_plan(rule, cfg)

    def test_which_profile_a_games_check_runs_on(self):
        quick, long = make_profile(), make_profile('Long')
        self.default(quick)
        self.assertEqual(self.plan().profile_name, 'Quick check')
        self.assertEqual(self.plan(game=long.id).profile_name, 'Long')
        self.assertEqual(self.plan(game=long.id, league=game_check.PROFILE_GLOBAL).profile_name, 'Quick check')
        gone = self.plan(game=999)
        self.assertEqual((gone.profile_name, gone.profile_gone), ('Quick check', True))
        self.assertEqual(gone.profile_words(), 'the health check profile "Quick check", since the profile '
                                               'chosen for it was deleted')

    def test_with_no_default_it_is_the_global_settings(self):
        self.default(None)
        self.assertIsNone(self.plan().profile_id)
        self.assertEqual(self.plan().profile_words(), 'the global health check settings')


class SkipChoiceTests(unittest.TestCase):
    def test_what_is_an_answer(self):
        for raw in (None, 1, 24, 'ever'):
            self.assertEqual(check_skip.parse(raw), (raw, None))
        for raw in (0, -1, True, 1.5, '24', 'always', ''):
            with self.subTest(raw=raw):
                self.assertIn('whole number of 1 or more', check_skip.parse(raw)[1])


class ProfileSkipApiTests(_Base):
    def post(self, skip):
        return self.client.post('/api/health-check-profiles', json={'name': 'P', 'skip_checked': skip})

    def test_it_is_stored_as_the_answer_it_was_given(self):
        for skip in (None, 24, 'ever'):
            with self.subTest(skip=skip):
                pid = self.post(skip).get_json()['profile']['id']
                db.session.expire_all()
                self.assertEqual(db.session.get(HealthCheckProfile, pid).skip_checked, skip)

    def test_hours_nobody_could_mean_are_refused(self):
        for skip in (0, 'x', 2.5, True):
            with self.subTest(skip=skip):
                self.assertEqual(self.post(skip).status_code, 400)

    def test_the_list_says_what_it_skips(self):
        self.post(48)
        self.assertIn('checked in the last 48 hours', self.client.get('/health-check-profiles').get_data(as_text=True))


class SkipRunTests(_Base):
    """run_on_demand_test_job() on a profile that skips."""

    def setUp(self):
        super().setUp()
        account = seed.make_account()
        self.recent, self.old, self.never = (seed.make_channel(account, name=n) for n in ('Recent', 'Old', 'Never'))
        checked(self.recent, 2, status='FAILED')
        checked(self.old, 60)
        self.job = seed.make_test_job(name='List', channels=[self.recent, self.old, self.never])
        db.session.flush()
        self.job_id = self.job.id
        db.session.commit()

    def run_job(self, subset=None, **kw):
        ran = []

        def loop(_app, streams, *a, **kw):
            ran.extend(ch.name for stream in streams for ch in stream)
            return True
        with mock.patch('app.channel_tester.imminent_recording_conflict', return_value=None), \
                mock.patch('app.channel_tester._run_channel_loop', side_effect=loop):
            channel_tester.run_on_demand_test_job(self.t.app, self.job_id, channel_id_subset=subset, **kw)
        db.session.expire_all()
        self.job = db.session.get(OnDemandTestJob, self.job_id)
        return sorted(ran)

    def on(self, skip):
        self.job.profile_id = make_profile(f'Skip {skip}', skip_checked=skip).id
        db.session.commit()

    def test_no_skip_tests_every_channel_and_says_nothing(self):
        self.assertEqual(self.run_job(), ['Never', 'Old', 'Recent'])
        self.assertIsNone(self.job.last_run_note)

    def test_hours_leave_out_what_was_checked_within_them(self):
        self.on(24)
        self.assertEqual(self.run_job(), ['Never', 'Old'])
        self.assertEqual(self.job.last_run_note, 'It left out 1 of its 3 channels: it was checked in the last '
                                                 '24 hours, and its health check profile skips those.')

    def test_ever_tests_only_channels_never_checked(self):
        self.on('ever')
        self.assertEqual(self.run_job(), ['Never'])
        self.assertIn('left out 2 of its 3 channels: each was checked before', self.job.last_run_note)

    def test_the_default_profiles_skip_applies_to_a_check_that_names_none(self):
        self.default(make_profile(skip_checked='ever'))
        self.assertEqual(self.run_job(), ['Never'])

    def test_channels_a_person_named_are_tested_whatever_it_skips(self):
        self.on('ever')
        self.assertEqual(self.run_job(subset=[self.recent.id]), ['Recent'])
        self.assertIsNone(self.job.last_run_note)

    def test_a_new_checks_first_run_tests_what_was_picked_for_it(self):
        self.on('ever')
        self.assertEqual(self.run_job(asked_for=[self.recent.id]), ['Never', 'Recent'])
        self.assertIn('left out 1 of its 3 channels', self.job.last_run_note)
        with patched_run_start() as start:
            r = self.client.post('/api/channel-tests/on-demand', json={
                'group_name': 'Picked', 'channel_ids': [self.recent.id], 'action': 'start'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(start.call_args.kwargs['asked_for'], [self.recent.id])

    def test_a_pick_waiting_in_line_survives_the_whole_run_that_takes_its_place(self):
        self.on('ever')
        check_line.add_job(self.job_id, [self.recent.id])
        self.assertEqual(self.run_job(), ['Never', 'Recent'])
        self.assertIsNone(check_line.for_job(self.job_id))

    def test_a_pick_merged_with_a_waiting_whole_run_is_still_owed(self):
        for first, second in (([self.recent.id], None), (None, [self.recent.id])):
            with self.subTest(first=first):
                check_line.add_job(self.job_id, first)
                check_line.add_job(self.job_id, second)
                entry = check_line.for_job(self.job_id)
                request = check_line._request(entry)
                self.assertEqual((request['channel_ids'], request['asked_for']), (None, [self.recent.id]))
                check_line.cancel(entry.id)

    def test_a_pick_merged_into_a_deferred_whole_run_is_still_owed(self):
        for args, new, want in (([1], [7], (None, [7])), ([1, [7]], None, (None, [7])),
                                ([1, None, [7]], [8], (None, [7, 8])), ([1, [7]], [8], ([7, 8], []))):
            with self.subTest(args=args), mock.patch.object(
                    scheduler, '_scheduler', mock.Mock(get_job=lambda _id, a=args: SimpleNamespace(args=a))):
                self.assertEqual(scheduler._merged_retry(1, new), want)

    def test_nothing_left_is_a_finished_run_that_says_so_everywhere_its_last_run_is_shown(self):
        checked(self.never, 1)
        self.on('ever')
        self.assertEqual(self.run_job(), [])
        self.assertEqual(self.job.status, 'COMPLETED', 'not cancelled, and not a failure')
        self.assertIn('It had nothing to test: every one of its 3 channels was checked before', self.job.last_run_note)
        page = self.client.get(f'/channel-groups/{self.job.group_id}').get_data(as_text=True)
        self.assertIn('It had nothing to test', page)
        self.assertIn('It had nothing to test', self.client.get('/channel-groups').get_data(as_text=True))

    def test_the_next_run_takes_the_note_away(self):
        self.on(24)
        self.run_job()
        self.job.profile_id = None
        db.session.commit()
        self.run_job()
        self.assertIsNone(self.job.last_run_note)

    def test_a_resume_leaves_out_what_the_run_would_and_says_when_nothing_is_left(self):
        self.on('ever')
        self.job.status = 'CANCELLED'
        db.session.commit()
        url = f'/api/channel-tests/on-demand/{self.job.id}/resume'
        with mock.patch('app.routes.channel_tests._start_or_wait', return_value=({}, 200)) as start:
            self.client.post(url, json={})
        self.assertEqual(start.call_args.kwargs['subset'], [self.never.id])
        checked(self.never, 1)
        r = self.client.post(url, json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn('Nothing is left to test', r.get_json()['error'])

    def test_a_resume_tries_a_failure_of_its_own_again_and_keeps_what_was_left_out_said(self):
        self.on(24)
        at = datetime.utcnow() - timedelta(minutes=5)
        seed.make_channel_test(self.old, status='FAILED', job_id=self.job_id, test_started_at=at, test_ended_at=at)
        self.job.status = 'CANCELLED'
        db.session.commit()
        with patched_run_start() as start:
            r = self.client.post(f'/api/channel-tests/on-demand/{self.job_id}/resume', json={})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        subset = start.call_args.kwargs['subset']
        self.assertEqual(sorted(subset), sorted([self.old.id, self.never.id]))
        self.run_job(subset=subset)
        self.assertIn('left out 1 of its 3 channels', self.job.last_run_note)


class GameSkipTests(_Game):
    """A game's check: the profile's skip on its league's list of channels, and "ever"."""

    wide = OwnPlanTests.wide
    start = OwnPlanTests.start

    def league(self, plan):
        chans = self.wide(3)
        checked(chans[0], 3)
        p = make_profile(skip_checked=24)
        self.t.sandbox_config({'channel_testing': {
            'default_profile_id': p.id, 'connect_retries': 0, 'wait_between_channels_seconds': 0},
            'sports_data': {'game_times': {'check_games': 'all', 'leagues': {'9201': {'check_plan': plan}}}}})
        with mock.patch.object(channel_tester, 'run_channel_test', side_effect=self._fake_test), \
                mock.patch.object(channel_tester, '_interruptible_sleep'):
            self.assertIsNone(channel_tester.start_game_check(self.t.app, self.event.id, wait=True, manual=False))
        return chans

    def test_a_leagues_number_of_channels_skips_what_its_profile_does(self):
        chans = self.league({'rule': 'checks', 'count': 3})
        self.assertEqual(sorted(self.checked), sorted(c.id for c in chans[1:]))

    def test_a_plan_that_stops_at_enough_work_ignores_it(self):
        chans = self.league({'rule': 'working', 'count': 3, 'max_checks': 6})
        self.assertIn(chans[0].id, self.checked)

    def test_a_person_can_check_only_channels_never_checked(self):
        chans = self.wide(3)
        checked(chans[0], 900)
        words = self.start(rule='checks', count=3, skip_checked_hours='ever')
        self.assertEqual(sorted(self.checked), sorted(c.id for c in chans[1:]))
        self.assertIn('skipping channels that were ever checked (1 was)', words)

    def test_a_persons_answer_wins_over_the_profiles(self):
        chans = self.wide(2)
        checked(chans[0], 3)
        self.start(rule='checks', count=2, profile_id=make_profile(skip_checked='ever').id)
        self.assertEqual(sorted(self.checked), sorted(c.id for c in chans))


class MigrationTests(unittest.TestCase):
    def test_it_adds_its_columns_and_runs_again_from_the_top(self):
        from app.migrations import _m202_skip_checked
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.executescript('CREATE TABLE health_check_profiles (id INTEGER PRIMARY KEY, name TEXT);'
                           'CREATE TABLE on_demand_test_jobs (id INTEGER PRIMARY KEY);'
                           'CREATE TABLE channel_tests (id INTEGER PRIMARY KEY);'
                           "INSERT INTO health_check_profiles VALUES (1, 'Quick');")
        for _ in range(2):
            _m202_skip_checked(conn, conn.cursor())
        self.assertEqual(conn.execute('SELECT name, skip_checked FROM health_check_profiles').fetchall(),
                         [('Quick', None)])
        self.assertIn('last_run_note', [r[1] for r in conn.execute('PRAGMA table_info(on_demand_test_jobs)')])


if __name__ == '__main__':
    unittest.main()
