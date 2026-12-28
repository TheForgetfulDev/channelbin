"""A running check in words, a line per IPTV account (app/tester_view.py, dev/changelog/2436).

    python3 -m unittest tests.test_tester_view
"""
import os
import sys
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from app import channel_tester, connection_limits as connlim, stream_tests, test_workers  # noqa: E402
from app.database import AccountLogin, Login, db  # noqa: E402
from app.tester_view import live_run  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402


def account(account_id, name, state=test_workers.STATE_IDLE, **more):
    return {'account_id': account_id, 'account_name': name, 'state': state, 'why': '', 'cannot': '',
            'rest_started_at': None, 'rest_seconds': None, 'last_test': None, **more}


def in_flight(account_id, name='CW East', started='2026-12-28T10:00:00'):
    return {'account_id': account_id, 'channel_id': 7, 'channel_name': name,
            'channel_url': 'http://x/***', 'started_at': started, 'live_bytes': 5, 'drop_count': 0,
            'screenshot_url': None}


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.ctx = self.t.app.app_context()
        self.ctx.push()
        self.a = seed.make_account(name='Alpha')
        self.b = seed.make_account(name='Bravo')
        self.a.color = '#123456'
        db.session.commit()

    def tearDown(self):
        with channel_tester._lock:
            channel_tester._state = channel_tester.RunState()
        self.ctx.pop()
        self.t.cleanup()

    def live(self, accounts, tests=(), **more):
        return live_run({'is_running': True, 'accounts': accounts, 'tests': list(tests),
                         'completed_channels': 1, 'total_channels': 4, **more})


class LineTests(_Case):
    def test_one_account_or_no_run_has_no_lines(self):
        self.assertIsNone(self.live([account(self.a.id, 'Alpha')]))
        self.assertIsNone(self.live([account(self.a.id, 'Alpha'), account(self.b.id, 'Bravo')],
                                    is_running=False))

    def test_the_heading_counts_resting_accounts_and_not_ones_that_cannot_test(self):
        rest = dict(state=test_workers.STATE_RESTING, rest_started_at='2026-12-28T10:00:00', rest_seconds=30.0)
        both = self.live([account(self.a.id, 'Alpha', **rest), account(self.b.id, 'Bravo', **rest)])
        self.assertEqual(both['heading'], 'Testing on 2 accounts')
        one = self.live([account(self.a.id, 'Alpha', **rest), account(self.b.id, 'Bravo', cannot='It is blocked right now')])
        self.assertEqual(one['heading'], 'Testing on 1 of 2 accounts')
        self.assertEqual(one['summary'], 'Testing on 1 of 2 accounts. 1 of 4 channels done.')
        self.assertEqual(one['lines'][1]['short'], 'Not testing: it is blocked right now')

    def test_a_resting_line_keeps_its_last_test_and_when_the_rest_ends(self):
        last = {**in_flight(self.a.id), 'result': 'FAIL', 'screenshot_url': '/s/a.jpg'}
        line = self.live([account(self.a.id, 'Alpha', test_workers.STATE_RESTING, last_test=last,
                                  rest_started_at='2026-12-28T10:00:00', rest_seconds=30.0),
                          account(self.b.id, 'Bravo')])['lines'][0]
        self.assertEqual((line['kind'], line['result'], line['sub'], line['screenshot_url']),
                         ('resting', 'Failed', 'CW East', '/s/a.jpg'))
        self.assertEqual(line['rest_ends_at'], '2026-12-28T10:00:30')
        self.assertEqual(line['color'], '#123456')

    def test_a_test_about_to_be_refused_is_not_shown_as_a_channel_being_tested(self):
        accounts = [account(self.a.id, 'Alpha', test_workers.STATE_TESTING, cannot='It is blocked right now'),
                    account(self.b.id, 'Bravo', test_workers.STATE_TESTING)]
        lines = self.live(accounts, [in_flight(self.a.id, started=None), in_flight(self.b.id)])['lines']
        self.assertEqual([line['kind'] for line in lines], ['cannot', 'testing'])

    def test_every_account_state_has_words(self):
        for state in test_workers.STATES:
            rest = {'rest_started_at': '2026-12-28T10:00:00', 'rest_seconds': 3.0}
            with self.assertNoLogs('app.tester_view', 'WARNING'):
                line = self.live([account(self.a.id, 'Alpha', state, **rest), account(self.b.id, 'Bravo')])['lines'][0]
            self.assertTrue(line['title'] and line['short'], state)


class StandingWordsTests(_Case):
    def test_the_reason_names_what_has_the_connection_and_never_the_account(self):
        for kind, words in (('recording', 'a recording'), ('viewer', 'an IPTV player')):
            self.assertTrue(connlim.try_acquire(self.a.id, kind, 1))
            state, why = stream_tests.standing({self.a.id: 'Alpha'})[self.a.id]
            connlim.release(self.a.id, kind, 1)
            self.assertEqual((state, why), (stream_tests.STAND_CANNOT, f'Its connection is in use by {words}'))


    def test_an_account_a_run_gave_up_on_is_told_in_the_past(self):
        self.assertEqual(stream_tests.refused_words(self.a.id), 'It had no connection free')
        self.assertTrue(connlim.try_acquire(self.a.id, 'recording', 1))
        self.assertEqual(stream_tests.refused_words(self.a.id), 'Its connection was in use by a recording')
        connlim.release(self.a.id, 'recording', 1)

    def test_a_login_in_use_on_another_account_is_said(self):
        login = Login(name='shared', username='u', password='p')
        db.session.add(login)
        db.session.flush()
        for acc in (self.a, self.b):
            db.session.add(AccountLogin(account_id=acc.id, login_id=login.id))
        db.session.commit()
        self.assertTrue(connlim.try_acquire(self.b.id, 'recording', 1))
        self.addCleanup(connlim.release, self.b.id, 'recording', 1)
        self.assertEqual(stream_tests.standing({self.a.id: 'Alpha'})[self.a.id],
                         (stream_tests.STAND_CANNOT, 'Its login is in use on another account'))


class _OneTurnEach:
    """A source with one turn per account, `turn(account)` for each."""
    def __init__(self, turn):
        self.turn, self.had = turn, set()

    def has_more(self, account_id):
        return account_id not in self.had

    def next_for(self, account_id):
        self.had.add(account_id)
        return self.turn(account_id)


class CannotTests(unittest.TestCase):
    def test_a_reason_ends_with_the_worker_unless_the_run_gave_the_account_up(self):
        def turn(account_id):
            workers.note_cannot(account_id, 'why', lasting=account_id == 2)
            return lambda: True
        workers = test_workers.AccountWorkers(_OneTurnEach(turn), 0, lambda: False)
        workers.run([(1, 'a'), (2, 'b')])
        self.assertEqual([e['cannot'] for e in workers.status()], ['', 'why'])

    def test_a_worker_that_died_says_so(self):
        def turn(_account_id):
            raise RuntimeError('boom')
        workers = test_workers.AccountWorkers(_OneTurnEach(turn), 0, lambda: False,
                                              on_error=lambda *a, **kw: None)
        workers.run([(1, 'a')])
        self.assertIn('internal error', workers.status()[0]['cannot'])


class WorkersTests(unittest.TestCase):
    def test_accounts_are_listed_by_name_and_one_that_joins_goes_last(self):
        class Source:
            def has_more(self, _a):
                return False

            def next_for(self, _a):
                return None

        workers = test_workers.AccountWorkers(Source(), 0, lambda: False)
        workers.run([(3, 'zed'), (1, 'Mid'), (2, 'alpha')])
        workers.ensure(9, 'Aardvark')
        workers.join()
        self.assertEqual([e['account_name'] for e in workers.status()], ['alpha', 'Mid', 'zed', 'Aardvark'])


class PagesTests(_Case):
    """What each page is served with while a check runs on two accounts. Home has its lines from
    the start; the check's page has its heading and form, and its script draws the lines."""

    def _running(self):
        chans = [seed.make_channel(acc, name=n) for acc, n in ((self.a, 'CW East'), (self.b, 'CW West'))]
        job = seed.make_test_job(name='Nightly', channels=chans, status='RUNNING')
        db.session.commit()
        status = {**channel_tester.get_status(), 'is_running': True, 'current_job_id': job.id,
                  'current_phase': 'testing', 'total_channels': 2, 'tests': [in_flight(self.a.id)],
                  'accounts': [account(self.a.id, 'Alpha', test_workers.STATE_TESTING),
                               account(self.b.id, 'Bravo', cannot='It is blocked right now')]}
        return job, mock.patch.object(channel_tester, 'get_status', return_value=status)

    def test_home_lists_the_accounts_under_the_check(self):
        _job, running = self._running()
        with running:
            html = self.t.client.get('/').get_data(as_text=True)
            polled = self.t.client.get('/api/channel-tests/active-run').get_json()
        card = html.split('id="hc-accts"')[1].split('card-foot')[0]
        self.assertIn('Testing on 1 of 2 accounts', card)
        self.assertIn('CW East', card)
        self.assertIn('Not testing: it is blocked right now', card)
        self.assertEqual(len(polled['live']['lines']), 2)

    def test_every_test_in_flight_reads_as_running_in_the_activity_list(self):
        """A test's row is written as FAILED before it ends (dev/docs/BUGS.md 2026-12-28): with a
        test on each account, only the first was shown as running and the rest as failed."""
        chans = [seed.make_channel(acc, name=n) for acc, n in ((self.a, 'CW East'), (self.b, 'CW West'))]
        group = seed.make_group(name='CW', members=chans, in_guide=False)
        for ch in chans:
            seed.make_channel_test(ch, job_id=group.check.id, status='FAILED')
        db.session.commit()
        status = {**channel_tester.get_status(), 'is_running': True,
                  'tests': [{**in_flight(ch.account_id), 'channel_id': ch.id} for ch in chans]}
        with mock.patch.object(channel_tester, 'get_status', return_value=status):
            html = self.t.client.get(f'/channel-groups/{group.id}').get_data(as_text=True)
        activity = html.split('id="gd-activity"')[1]
        self.assertEqual(activity.count('b-running'), 2)

    def test_the_task_chip_counts_the_accounts(self):
        _job, running = self._running()
        with running:
            tasks = self.t.client.get('/api/nav-status').get_json()['activity']['background']['tasks']
        self.assertIn('Testing on 1 of 2 accounts. 0 of 2 channels done.', [t['detail'] for t in tasks])

    def test_the_checks_page_opens_on_the_lines(self):
        job, running = self._running()
        with running:
            html = self.t.client.get(f'/channels/health-checks/{job.id}', follow_redirects=True).get_data(as_text=True)
            polled = self.t.client.get('/api/channel-tests/status').get_json()
        self.assertIn('class="card gd-hero is-many"', html)
        self.assertIn('Testing on 1 of 2 accounts. 0 of 2 channels done.', html)
        self.assertEqual(polled['live']['heading'], 'Testing on 1 of 2 accounts')

    def test_a_collections_page_opens_on_the_same_cards_as_a_merged_channels(self):
        from app import channel_collections as cc
        chans = [seed.make_channel(acc, name=n) for acc, n in ((self.a, 'CW East'), (self.b, 'CW West'))]
        coll_id = cc.make_collection('Films', '', [ch.id for ch in chans])['id']
        job = cc.check_job(cc.of_collection(coll_id))
        job.status = 'RUNNING'
        db.session.commit()
        job_id = job.id
        url = f'/channel-collections/{coll_id}'
        _other, running = self._running()
        with running:
            html = self.t.client.get(url).get_data(as_text=True)
        self.assertRegex(html, r'<section id="gd-hero" class="card gd-hero" style="display:none">')
        with running as get_status:
            get_status.return_value = {**get_status.return_value, 'current_job_id': job_id}
            html = self.t.client.get(url).get_data(as_text=True)
        self.assertIn('<section id="gd-hero" class="card gd-hero is-many" style="">', html)
        self.assertIn('Testing on 1 of 2 accounts', html)
        self.assertLess(html.index('id="gd-log-card"'), html.index('id="cl-tabs"'))


class RunEndTests(_Case):
    def test_a_finished_run_lists_no_accounts(self):
        state = channel_tester.RunState(is_running=True, workers=test_workers.AccountWorkers(None, 0, lambda: True))
        state.clear()
        self.assertIsNone(state.workers)


if __name__ == '__main__':
    unittest.main()
