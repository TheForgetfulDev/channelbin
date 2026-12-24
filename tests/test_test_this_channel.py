"""Testing one channel, or a few picked in the search, makes a channel collection
(dev/changelog/2280).

A merged channel is copies of one channel that record as one, so a channel somebody only wants
tested goes in a channel collection: made with the name typed, its one check on the profile
picked, run now, put on a schedule or left with none as the dialog asked - never the daily
schedule a collection made from Search starts with. The group-create flow, which names a group,
still makes a merged channel. No dev/docs/BUGS.md entry: a choice changed, not a defect.

  python3 -m unittest tests.test_test_this_channel
"""
import os
import re
import unittest
from datetime import datetime, timedelta
from unittest import mock

from app import channel_collections as cc, db, output_arrangement
from app.database import ChannelCollection, ChannelGroup, HealthCheckProfile, OnDemandTestJob
from tests.support import seed
from tests.support.app import make_test_app
from tests.support.fakes import patched_run_start

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(REPO, rel), encoding='utf-8') as fh:
        return fh.read()


class TestThisChannelTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        acc = seed.make_account()
        self.chans = [seed.make_channel(acc, name=n) for n in ('FS1', 'FS2')]
        self.profile = HealthCheckProfile(name='Quick', test_duration_seconds=5)
        db.session.add(self.profile)
        db.session.commit()
        output_arrangement.reconcile()

    def post(self, status=200, **body):
        base = {'name': 'FS1', 'channel_ids': [self.chans[0].id], 'action': 'queue',
                'profile_id': self.profile.id}
        r = self.t.client.post('/api/channel-tests/on-demand', json={**base, **body})
        self.assertEqual(r.status_code, status, r.get_data(as_text=True))
        db.session.expire_all()
        return r.get_json()

    def job(self, answer):
        return db.session.get(OnDemandTestJob, answer['job_id'])

    def test_it_makes_a_collection_holding_the_channel_and_no_merged_channel(self):
        got = self.post()
        coll = db.session.get(ChannelCollection, got['collection_id'])
        self.assertEqual((coll.name, got['collection_name']), ('FS1', 'FS1'))
        self.assertEqual(got['detail_url'], f'/channel-collections/{coll.id}')
        self.assertEqual(self.t.client.get(got['detail_url']).status_code, 200)
        self.assertEqual(cc.check_target_ids(cc.of_collection(coll.id)), [self.chans[0].id])
        self.assertEqual(ChannelGroup.query.count(), 0)

    def test_several_picked_in_the_search_go_in_one(self):
        got = self.post(channel_ids=[c.id for c in self.chans])
        self.assertEqual(got['channel_count'], 2)
        self.assertEqual(ChannelCollection.query.count(), 1)

    def test_left_unscheduled_it_has_the_profile_and_no_schedule(self):
        job = self.job(self.post())
        self.assertEqual((job.status, job.profile_id, job.name), ('QUEUED', self.profile.id, 'FS1 - health check'))
        self.assertFalse(job.recurring or job.recur_use_window)
        self.assertIsNone(job.scheduled_start_time)

    def test_run_now_starts_it_and_sets_no_schedule(self):
        with patched_run_start() as start:
            got = self.post(action='start')
        self.assertTrue(start.called)
        self.assertFalse(got['waiting'])
        self.assertFalse(self.job(got).recurring)

    def test_a_schedule_is_put_on_it(self):
        run_at = datetime.utcnow() + timedelta(days=1)
        with mock.patch('app.scheduler.schedule_on_demand_job', return_value=('aps-1', run_at)):
            job = self.job(self.post(action='schedule', recurring=True, recur_day=1, recur_time='03:00'))
        self.assertEqual((job.status, job.recur_day, job.recur_hour), ('SCHEDULED', 1, 3))
        self.assertFalse(job.recur_use_window)

    def test_a_name_another_collection_has_is_refused_and_nothing_is_made(self):
        self.post()
        self.assertIn('already a channel collection called "FS1"', self.post(409)['error'])
        self.assertEqual(ChannelCollection.query.count(), 1)

    def test_run_now_while_a_sync_holds_its_channels_back_says_so_and_starts_nothing(self):
        held = {'id': None}
        real = cc.make_collection

        def waits(*a, **kw):
            made = real(*a, **kw)
            made['refresh'] = {'queued': True, 'waiting_for': 'an account sync'}
            held.update(made)
            return made
        with patched_run_start() as start, mock.patch.object(cc, 'make_collection', waits):
            got = self.post(action='start')
        self.assertFalse(start.called)
        self.assertIn('once an account sync is done, so nothing ran yet', got['waiting_message'])

    def test_a_channel_with_no_provider_channel_yet_is_refused_and_nothing_is_made(self):
        # provider-channel-write-ok: a row as a sync stores it, before the fold gives it one
        self.chans[0].provider_channel_id = None
        db.session.commit()
        self.assertIn('has not finished adding this channel', self.post(409)['error'])
        self.assertEqual(ChannelCollection.query.count(), 0)

    def test_a_group_name_still_makes_a_merged_channel(self):
        got = self.post(group_name='Sharks')
        self.assertIn('group_id', got)
        self.assertEqual((ChannelGroup.query.count(), ChannelCollection.query.count()), (1, 0))

    def test_neither_page_sends_a_group_name(self):
        for js, fn in (('static/js/channel-detail.js', 'openCreateCheck()'), ('static/js/channel-search.js', 'testChannels(ids)')):
            body = re.search(re.escape(f'function {fn}') + r' \{.*?\n  \}\n', _read(js), re.S).group(0)
            self.assertNotIn('roupName', body, js)


if __name__ == '__main__':
    unittest.main()
