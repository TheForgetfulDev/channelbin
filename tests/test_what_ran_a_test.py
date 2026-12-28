"""What ran a health check test, said wherever its result is shown (app/test_sources.py,
dev/changelog/2279).

A result belongs to the channel, so a channel's page lists tests of checks it never set up. Each
says which check ran it, with a link to that check's page: a merged channel's, a channel
collection's, the TV Guide's, a game's, the one before a recording, Test now or an account's
check. The words are looked up a kind at a time, never a test at a time. No dev/docs/BUGS.md
entry: a feature.

  python3 -m unittest tests.test_what_ran_a_test
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

from app import channel_collections as cc, channel_tester, db, output_arrangement, test_sources
from app.channel_collections_view import detail_context
from app.config import load_config
from app.database import ChannelTest, OnDemandTestJob
from tests.support import seed
from tests.support.app import make_test_app
from tests.support.iocount import IOCounter, all_engines
from tests.support.kept_off import league_and_game


class _Base(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.acc = seed.make_account()
        self.ch = seed.make_channel(self.acc, name='FS1')
        db.session.commit()

    def result(self, **kw):
        at = datetime.utcnow() - timedelta(hours=1)
        t = seed.make_channel_test(self.ch, all_null=False, status='COMPLETED', test_started_at=at,
                                   test_ended_at=at, **kw)
        db.session.commit()
        return t

    def said(self, **kw):
        t = self.result(**kw)
        got = test_sources.sources([t])[t.id]
        return got['by'], got['url']


class WordsTests(_Base):
    def test_a_merged_channels_check(self):
        grp = seed.make_group(name='Sharks', members=[self.ch], recording=False)
        self.assertEqual(self.said(job_id=grp.check.id),
                         ('the health check of merged channel "Sharks"', f'/channel-groups/{grp.id}'))

    def test_a_channel_collections_check(self):
        output_arrangement.reconcile()
        made = cc.make_collection('Films', channel_ids=[self.ch.id])
        self.assertEqual(self.said(job_id=made['job_id']),
                         ('the health check of channel collection "Films"',
                          f"/channel-collections/{made['id']}"))

    def test_the_tv_guides_check(self):
        by, url = self.said(job_id=OnDemandTestJob.query.filter_by(is_system=True).one().id)
        self.assertEqual(by, "the TV Guide's health check")
        self.assertTrue(url)

    def test_a_games_check_and_the_one_before_a_recording_open_their_pages(self):
        _league, event = league_and_game()
        rec = seed.make_recording(name='Late game', channel_id=self.ch.id)
        db.session.commit()
        by, game_url = self.said(game_check_event_id=event.id)
        self.assertIn('Pretend Final', by)
        by, rec_url = self.said(pre_check_recording_id=rec.id)
        self.assertEqual(by, 'the check before recording "Late game"')
        for url in (game_url, rec_url):
            self.assertEqual(self.t.client.get(url).status_code, 200, url)

    def test_one_with_no_owner_is_told_apart_by_the_kind_of_run(self):
        self.assertEqual(self.said(run_kind='one_off'), ('Test now', None))
        self.assertEqual(self.said(run_kind='stream_check'), ("an account's check of its streams", None))
        self.assertEqual(self.said(run_kind='job'), ('a health check deleted since', None))
        # A row from before the kind was stored.
        self.assertIn('a test on its own', self.said()[0])

    def test_one_whose_check_game_or_recording_is_gone_still_says_what_it_was(self):
        self.assertEqual(self.said(job_id=99991), ('a health check deleted since', None))
        self.assertEqual(self.said(game_check_event_id=99991), ("a game's health check", None))
        self.assertEqual(self.said(pre_check_recording_id=99991), ('the check before a recording', None))

    def test_the_lookups_do_not_grow_with_the_tests(self):
        def tests(n):
            out = []
            for i in range(n):
                grp = seed.make_group(name=f'G{n}-{i}', members=[self.ch], recording=False)
                out.append(self.result(job_id=grp.check.id))
            return out
        few, many = tests(2), tests(12)
        cost = []
        for some in (few, many):
            [t.job_id for t in some]    # loaded before counting
            with IOCounter(all_engines()) as c:
                test_sources.sources(some)
            cost.append(c.queries)
        self.assertGreater(cost[0], 0)
        self.assertEqual(cost[0], cost[1])


class StoredTests(_Base):
    def test_a_test_keeps_the_kind_of_run_it_was_part_of(self):
        """Stopped before it opens the stream, so the row is all that is made."""
        for kind in ('one_off', 'stream_check'):
            with self.subTest(kind), mock.patch.object(channel_tester, '_is_stop_requested', return_value=True):
                channel_tester._reset_run_state(run_kind=kind, label='test')
                try:
                    channel_tester._run_channel_test_inner(
                        self.t.app, self.ch.id,
                        channel_tester.ActiveTest(account_id=self.ch.account_id))
                finally:
                    channel_tester._end_run()
                db.session.expire_all()
                newest = ChannelTest.query.order_by(ChannelTest.id.desc()).first()
                self.assertEqual(newest.run_kind, kind)


class PagesTests(_Base):
    def test_a_channels_history_says_it_in_both_lists_with_a_link(self):
        grp = seed.make_group(name='Sharks', members=[self.ch], recording=False)
        self.result(job_id=grp.check.id)
        self.result(run_kind='one_off')
        html = self.t.client.get(f'/channels/{self.ch.id}?tab=history').get_data(as_text=True)
        link = rf'<a href="/channel-groups/{grp.id}">the health check of merged channel'
        self.assertRegex(html, rf'data-test-ran-by>By {link}')
        self.assertRegex(html, r'data-test-ran-by>By Test now</div>')
        self.assertRegex(html, rf'<span>by {link}')
        self.assertIn('<span>by Test now</span>', html)

    def test_a_merged_channels_activity_says_it_too(self):
        grp = seed.make_group(name='Sharks', members=[self.ch], recording=False)
        self.result(job_id=grp.check.id)
        html = self.t.client.get(f'/channel-groups/{grp.id}').get_data(as_text=True)
        self.assertIn(f'<span>by <a href="/channel-groups/{grp.id}">the health check of merged channel', html)

    def test_a_collections_row_names_another_checks_result_and_never_its_own(self):
        output_arrangement.reconcile()
        made = cc.make_collection('Films', channel_ids=[self.ch.id])

        def row():
            with self.t.app.test_request_context():
                [item] = detail_context(made['id'], load_config())['boot']['items']
                return item['ran_by']
        self.result(run_kind='one_off')
        self.assertEqual(row()['label'], 'From Test now')
        at = datetime.utcnow()
        seed.make_channel_test(self.ch, all_null=False, status='COMPLETED', test_started_at=at,
                               test_ended_at=at, job_id=made['job_id'])
        db.session.commit()
        self.assertIsNone(row())


if __name__ == '__main__':
    unittest.main()
