"""How long a health check takes on several accounts at once (app/check_length.py,
dev/changelog/2441). The estimate added every channel up as if one account tested them all
(dev/docs/BUGS.md 2026-12-28): 53 channels on four accounts read as 13 minutes and took 202 s."""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402

from app import check_window, db  # noqa: E402
from app.check_length import accounts_by_stream, run_length  # noqa: E402
from app.database import AccountBlock, AccountLogin, HealthCheckProfile, Login  # noqa: E402

CT = {'test_duration_seconds': 5, 'wait_between_channels_seconds': 10}


class RunLengthTests(unittest.TestCase):
    """5 s a test and 10 s between an account's own."""

    def length(self, streams, **kw):
        return tuple(run_length(streams, 5, 10, **kw))

    def test_one_account_waits_between_channels_not_after_the_last(self):
        self.assertEqual(self.length([[1]] * 3), (35, 1))
        self.assertEqual(self.length([[1]]), (5, 1))
        self.assertEqual(self.length([]), (0, 0))

    def test_accounts_that_carry_everything_share_it(self):
        # 53 streams on four accounts: 14 turns for the busiest.
        self.assertEqual(self.length([[1, 2, 3, 4]] * 53), (14 * 5 + 13 * 10, 4))

    def test_what_one_account_alone_carries_sets_the_length(self):
        self.assertEqual(self.length([[1]] * 10 + [[2]] * 2), (10 * 5 + 9 * 10, 2))

    def test_a_channel_goes_to_whoever_is_free_first(self):
        # Account 2 takes the third while 1 rests, and 1 the fourth.
        self.assertEqual(self.length([[1], [2], [1, 2], [1]]), (35, 2))

    def test_an_account_with_nothing_left_for_it_is_not_counted(self):
        self.assertEqual(self.length([[1, 2]]), (5, 1))

    def test_accounts_on_one_login_take_turns(self):
        # Both rest 10 s after 5 s, so the second fits in the first's rest and starts 5 s late.
        self.assertEqual(self.length([[1, 2]] * 4, seats={1: 9, 2: 9}), (25, 2))
        self.assertEqual(self.length([[1, 2]] * 4), (20, 2))
        # With no rest to fit into, two accounts are no faster than one.
        self.assertEqual(run_length([[1, 2]] * 4, 5, 0, {1: 9, 2: 9}).seconds, 20)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.accounts = [seed.make_account(name=f'Account {i}') for i in range(3)]
        db.session.commit()

    def stream(self, name, accounts=None):
        """One provider channel on each of `accounts`; the first one's row."""
        rows = [seed.make_channel(a, name=name) for a in accounts or self.accounts]
        if len(rows) > 1:
            seed.one_stream(*rows)
        db.session.commit()
        return rows

    def able(self, *rows):
        (streams,), _seats = accounts_by_stream([[r.id for r in rows]])
        return streams

    def ids(self, *at):
        return [self.accounts[i].id for i in at]

    def test_a_check_that_lists_one_accounts_rows_counts_every_account(self):
        job = seed.make_test_job(channels=[self.stream(f'Ch {i}')[0] for i in range(6)])
        db.session.commit()
        terms = check_window.estimate_terms(job, CT)
        self.assertEqual((terms['seconds'], terms['channels'], terms['accounts']), (20, 6, 3))

    def test_two_rows_of_one_stream_are_one_test(self):
        rows = self.stream('News')
        self.assertEqual(self.able(*rows), [self.ids(0, 1, 2)])

    def test_what_cannot_test_is_left_out(self):
        rows = self.stream('News')
        rows[1].test_enabled = False
        now = datetime.utcnow()
        db.session.add(AccountBlock(account_id=self.accounts[2].id, start_time=now - timedelta(hours=1)))
        db.session.commit()
        self.assertEqual(self.able(rows[0]), [self.ids(0)])

    def test_a_channel_only_a_blocked_account_carries_is_still_counted(self):
        row, = self.stream('News', self.accounts[2:])
        db.session.add(AccountBlock(account_id=self.accounts[2].id,
                                    start_time=datetime.utcnow() - timedelta(hours=1)))
        db.session.commit()
        self.assertEqual(self.able(row), [self.ids(2)])

    def test_a_copy_the_provider_stopped_listing_is_left_out(self):
        rows = self.stream('News')
        now = datetime.utcnow()
        rows[2].last_seen_at, self.accounts[2].last_sync_at = now - timedelta(days=30), now
        db.session.commit()
        self.assertEqual(self.able(rows[0]), [self.ids(0, 1)])

    def test_accounts_take_turns_only_on_a_login_that_is_all_they_have(self):
        shared, own, big = (Login(name=n, username=n, password='x') for n in ('Shared', 'Own', 'Big'))
        shared.max_connections = own.max_connections = 1
        # No number of its own: it has the seats of the account whose playlist it is.
        big.playlist_account_id, self.accounts[2].max_connections = self.accounts[2].id, 2
        db.session.add_all([shared, own, big])
        db.session.flush()
        one, two, three = self.ids(0, 1, 2)
        link = AccountLogin(account_id=two, login_id=own.id, enabled=True)
        db.session.add_all([AccountLogin(account_id=one, login_id=shared.id), link,
                            AccountLogin(account_id=two, login_id=shared.id),
                            AccountLogin(account_id=three, login_id=big.id)])
        rows = self.stream('News')
        self.assertEqual(accounts_by_stream([[rows[0].id]])[1], {one: shared.id})
        link.enabled = False
        db.session.commit()
        self.assertEqual(accounts_by_stream([[rows[0].id]])[1], {one: shared.id, two: shared.id})

    def test_the_collections_page_names_the_accounts(self):
        from app import channel_collections as cc
        made = cc.make_collection('Mine', channel_ids=[self.stream(f'Ch {i}')[0].id for i in range(6)],
                                  profile_id=None, daily=False)
        db.session.commit()
        cid = made['id']
        html = self.t.client.get(f'/channel-collections/{cid}').get_data(as_text=True)
        self.assertIn('6 channels on 3 accounts at once, about ', html)

    def test_many_checks_are_read_together(self):
        """Home and the maintenance window ask for every check at once."""
        one, two, three = (self.stream(n)[0] for n in ('One', 'Two', 'Three'))

        def queries(lists):
            n = []
            from sqlalchemy import event
            from sqlalchemy.engine import Engine

            def seen(*_a):
                n.append(1)
            event.listen(Engine, 'before_cursor_execute', seen)
            try:
                accounts_by_stream(lists)
            finally:
                event.remove(Engine, 'before_cursor_execute', seen)
            return len(n)
        alone = queries([[one.id]])
        self.assertGreater(alone, 0)
        self.assertEqual(alone, queries([[one.id], [two.id, three.id], [three.id]]))

    def test_the_order_is_the_runs_own(self):
        """Channels only account one carries, first or last, change how long a run takes."""
        first, both = self.accounts[:1], self.accounts[:2]
        shared = [self.stream(f'A {i}', both)[0] for i in range(4)]
        alone = [self.stream(f'B {i}', first)[0] for i in range(4)]
        job = seed.make_test_job(channels=alone + shared)
        db.session.commit()
        self.assertEqual(check_window.estimate_terms(job, CT)['seconds'], 50)
        for place, m in enumerate(sorted(job.group.memberships, key=lambda m: m.channel_id)):
            m.position = place
        db.session.commit()
        self.assertEqual(check_window.estimate_terms(job, CT)['seconds'], 80)

    def test_a_collections_order_is_the_longest_unchecked_first(self):
        from app import channel_collections as cc, check_owner
        from app.database import OnDemandTestJob
        rows = [self.stream(n)[0] for n in ('Delta', 'Alpha', 'Bravo', 'Charlie')]
        now = datetime.utcnow()
        for row, hours in ((rows[0], 1), (rows[1], 5)):
            at = now - timedelta(hours=hours)
            seed.make_channel_test(row, all_null=False, status='COMPLETED', test_started_at=at, test_ended_at=at)
        made = cc.make_collection('Mine', channel_ids=[r.id for r in rows], daily=False)
        job = OnDemandTestJob.query.filter_by(collection_id=made['id']).one()
        got = check_owner.run_order_by_job([job])[job.id]
        self.assertEqual(got, [ch.id for ch in check_owner.run_channels(job)])
        self.assertEqual([db.session.get(type(rows[0]), i).name for i in got],
                         ['Bravo', 'Charlie', 'Alpha', 'Delta'])

    def test_the_dialogs_answer_is_the_checks_own(self):
        rows = [self.stream(f'Ch {i}')[0] for i in range(7)]
        rows.pop().test_enabled = False
        off = db.session.query(type(rows[0])).filter_by(name='Ch 6').first()
        fast = HealthCheckProfile(name='Fast', test_duration_seconds=1, wait_between_channels_seconds=0)
        db.session.add(fast)
        db.session.commit()
        post = self.t.client.post
        got = post('/api/channel-tests/estimate', json={'channel_ids': [r.id for r in rows + [off]]}).get_json()
        job = seed.make_test_job(channels=rows + [off])
        db.session.commit()
        from app.config import load_config
        own = check_window.estimate_terms(job, load_config()['channel_testing'])
        self.assertEqual(got['off'], 1)
        self.assertEqual(got['profiles'], [{'id': None, 'seconds': own['seconds'], 'accounts': 3},
                                           {'id': fast.id, 'seconds': 2, 'accounts': 3}])
        for bad in (None, [], 'x', ['x'], {'a': 1}):
            self.assertEqual(post('/api/channel-tests/estimate', json={'channel_ids': bad}).status_code, 400)


if __name__ == '__main__':
    unittest.main()
