"""Moving a merged channel, or its test-only channels, to a channel collection
(app/group_moves.py, DESIGN-collections.md 7.3, dev/changelog/2266).

What each move carries and what it leaves alone, what refuses it, and when the page offers it by
itself. No dev/docs/BUGS.md entry: a feature. Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_group_moves
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import (  # noqa: E402
    make_account, make_channel, make_channel_test, make_group, make_recording, one_stream)

from app import channel_collections as cc, db, group_moves  # noqa: E402
from app.database import (  # noqa: E402
    ChannelCollection, ChannelEvent, ChannelGroup, ChannelGroupEvent, ChannelGroupMember, ChannelTest,
    CHANNEL_UNGROUPED, GROUP_FORMAT_MANUAL, GROUP_MEMBER_PARTICIPATION, GROUP_MEMBERS_MOVED,
    GROUP_WARNING_COLLECTION, GROUP_WARNING_KINDS, OD_JOB_STATUS_COMPLETED, OD_JOB_STATUS_RUNNING,
    OD_JOB_STATUS_SCHEDULED, OnDemandTestJob, OutputCategoryChange, OutputDynamicMember,
    REC_STATUS_COMPLETED, REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED)

OLD = datetime.utcnow() - timedelta(days=30)
RAN = datetime.utcnow() - timedelta(days=1)
WINDOW = {'status': OD_JOB_STATUS_SCHEDULED, 'recurring': True, 'recur_use_window': True, 'recur_day': 0,
          'completed_at': RAN}


class Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.client = self.t.client
        self.account = make_account('Acct')

    def channels(self, *names):
        return [make_channel(self.account, name=n) for n in names]

    def group(self, members, name='Pretend Racing', job=None, **kw):
        kw.setdefault('recording', False)
        kw.setdefault('in_guide', False)
        kw.setdefault('created_at', OLD)
        grp = make_group(name=name, members=members, job=job or dict(WINDOW), **kw)
        db.session.commit()
        return grp

    def post(self, group_id, kind, name='Kept channels'):
        r = self.client.post(f'/api/channel-groups/{group_id}/collection', json={'kind': kind, 'name': name})
        db.session.remove()
        return r

    def by_channel(self, coll_id):
        return {m.channel_id: m for m in OutputDynamicMember.query.filter_by(collection_id=coll_id)}


class MoveAllTests(Case):
    def test_the_check_its_results_the_switches_and_the_delete_date_go_with_it(self):
        a, b = self.channels('Racer One', 'Racer Two')
        gone = datetime.utcnow().replace(microsecond=0) + timedelta(days=9)
        grp = self.group([a, b], test_disabled=[b.id], delete_at=gone)
        job_id, gid = grp.check.id, grp.id
        test = make_channel_test(a, job_id=job_id, status='COMPLETED')
        db.session.commit()
        ids = (a.id, b.id, test.id)
        r = self.post(gid, 'all', 'Racing')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        coll = db.session.get(ChannelCollection, r.get_json()['id'])
        self.assertEqual((coll.name, coll.delete_at), ('Racing', gone))
        job = db.session.get(OnDemandTestJob, job_id)
        self.assertEqual((job.collection_id, job.group_id, job.name), (coll.id, None, 'Racing - health check'))
        self.assertEqual((job.status, job.recurring, job.recur_use_window, job.completed_at),
                         (OD_JOB_STATUS_SCHEDULED, True, True, RAN), 'its schedule and last run are untouched')
        self.assertEqual(db.session.get(ChannelTest, ids[2]).job_id, job_id)
        members = self.by_channel(coll.id)
        self.assertEqual(set(members), {ids[0], ids[1]})
        self.assertTrue(all(m.sent and m.added_at for m in members.values()), 'in, and added by hand')
        self.assertIsNone(members[ids[0]].check_off_at)
        self.assertIsNotNone(members[ids[1]].check_off_at)
        self.assertIsNone(db.session.get(ChannelGroup, gid))
        self.assertEqual(ChannelGroupMember.query.count(), 0)
        line = OutputCategoryChange.query.filter_by(collection_id=coll.id).one()
        self.assertEqual((line.joined, line.trigger_label), (2, 'moved from the merged channel "Pretend Racing"'))
        said = {e.detail for e in ChannelEvent.query.filter_by(event_type=CHANNEL_UNGROUPED)}
        self.assertEqual(said, {'Moved from the merged channel "Pretend Racing" to the channel collection "Racing"'})

    def test_a_delete_date_already_past_does_not_go_with_it(self):
        # One kept past its date by a recording waits for a person. Carried, the date would have
        # the next sweep delete the collection and every result that moved.
        a, = self.channels('Racer One')
        grp = self.group([a], delete_at=datetime.utcnow() - timedelta(days=1))
        db.session.commit()
        shown = self.t.client.get(f'/api/channel-groups/{grp.id}/collection').get_json()
        self.assertEqual((shown['delete_at'], shown['delete_passed']), (None, True))
        made = self.post(grp.id, 'all', 'Racing').get_json()
        self.assertIsNone(db.session.get(ChannelCollection, made['id']).delete_at)

    def test_the_dialog_says_when_it_is_deleted(self):
        a, = self.channels('Racer One')
        gone = datetime.utcnow().replace(microsecond=0) + timedelta(days=9)
        grp = self.group([a], delete_at=gone)
        db.session.commit()
        shown = self.t.client.get(f'/api/channel-groups/{grp.id}/collection').get_json()
        self.assertEqual((shown['delete_at'], shown['delete_passed']), (f'{gone.isoformat()}Z', False))

    def test_a_name_with_braces_moves(self):
        a, = self.channels('Racer One')
        grp = self.group([a], name='Racing {all}')
        r = self.post(grp.id, 'all', 'Racing {all}')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

    def refused(self, grp, kind, words, status=409):
        gid, before = grp.id, ChannelGroupMember.query.count()
        r = self.post(gid, kind)
        self.assertEqual(r.status_code, status, r.get_data(as_text=True))
        self.assertIn(words, r.get_json()['error'])
        self.assertIsNotNone(db.session.get(ChannelGroup, gid))
        self.assertEqual(ChannelGroupMember.query.count(), before)
        self.assertEqual(ChannelCollection.query.count(), 0, 'nothing is half made')

    def test_one_that_records_is_refused(self):
        self.refused(self.group(self.channels('A'), recording=True), 'all', 'Recording is on for some')

    def test_one_in_the_guide_is_refused(self):
        self.refused(self.group(self.channels('A'), in_guide=True), 'all', 'in the TV Guide')

    def test_a_running_check_refuses_it(self):
        self.refused(self.group(self.channels('A'), job={'status': OD_JOB_STATUS_RUNNING}), 'all', 'is running')

    def test_a_running_recording_refuses_it(self):
        a, = self.channels('A')
        grp = self.group([a])
        make_recording(channel=a, group_id=grp.id, status=REC_STATUS_IN_PROGRESS)
        db.session.commit()
        self.refused(grp, 'all', 'A recording from it is running')

    def test_a_scheduled_recording_refuses_it_and_is_not_cancelled(self):
        a, = self.channels('A')
        grp = self.group([a])
        rec = make_recording(channel=a, group_id=grp.id, status=REC_STATUS_SCHEDULED, name='Race night')
        db.session.commit()
        self.refused(grp, 'all', 'Race night')
        self.assertEqual(rec.status, REC_STATUS_SCHEDULED)

    def test_a_taken_name_is_refused(self):
        grp = self.group(self.channels('A'))
        cc.make_collection('Kept channels')
        r = self.post(grp.id, 'all')
        self.assertEqual(r.status_code, 409)
        self.assertEqual(ChannelCollection.query.count(), 1)

    def test_a_kind_it_does_not_know_is_refused(self):
        self.assertEqual(self.post(self.group(self.channels('A')).id, 'everything').status_code, 400)


class SplitTests(Case):
    def big(self, job=None, **kw):
        self.chans = self.channels('West', 'East', 'North', 'South')
        off = [c.id for c in self.chans[1:]]
        return self.group(self.chans, name='Pretend Network', recording=True, disabled=off, in_guide=True,
                          job=job, **kw)

    def test_the_test_only_channels_move_and_what_stays_is_untouched(self):
        grp = self.big(test_disabled=())
        west, east, north, south = [c.id for c in self.chans]
        copy = make_channel(self.account, name='East copy')
        one_stream(self.chans[1], copy)
        gid, src = grp.id, grp.check.id
        kept = make_channel_test(self.chans[0], job_id=src, status='COMPLETED').id
        theirs = [make_channel_test(self.chans[1], job_id=src, status='COMPLETED').id,
                  make_channel_test(copy, job_id=src, status='COMPLETED').id]
        other = make_channel_test(self.chans[1], status='COMPLETED').id
        db.session.commit()
        r = self.post(gid, 'test_only', 'Every Pretend Network')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        coll_id = r.get_json()['id']
        self.assertEqual(r.get_json()['channels'], 3)
        self.assertEqual(set(self.by_channel(coll_id)), {east, north, south})
        stay = ChannelGroupMember.query.filter_by(group_id=gid).one()
        self.assertEqual((stay.channel_id, stay.recording_enabled, stay.test_enabled), (west, True, True))
        self.assertTrue(db.session.get(ChannelGroup, gid).in_guide)
        self.assertEqual(ChannelGroupEvent.query.filter_by(event_type=GROUP_MEMBER_PARTICIPATION).count(), 0)
        self.assertEqual(ChannelGroupEvent.query.filter_by(group_id=gid, event_type=GROUP_MEMBERS_MOVED).count(), 1)
        job = OnDemandTestJob.query.filter_by(collection_id=coll_id).one()
        self.assertNotEqual(job.id, src)
        self.assertEqual(OnDemandTestJob.query.filter_by(group_id=gid).one().id, src)
        self.assertEqual((job.status, job.recurring, job.recur_use_window, job.recur_day, job.completed_at),
                         (OD_JOB_STATUS_SCHEDULED, True, True, 0, RAN))
        self.assertEqual({t: db.session.get(ChannelTest, t).job_id for t in [kept, *theirs, other]},
                         {kept: src, theirs[0]: job.id, theirs[1]: job.id, other: None},
                         'their results from this check go along, on any account, and no other check\'s do')

    def test_a_paused_schedule_is_copied_paused(self):
        grp = self.big(job={**WINDOW, 'recur_paused': True})
        coll_id = self.post(grp.id, 'test_only').get_json()['id']
        job = OnDemandTestJob.query.filter_by(collection_id=coll_id).one()
        self.assertEqual((job.status, job.recur_paused, job.status_before_schedule),
                         (OD_JOB_STATUS_SCHEDULED, True, OD_JOB_STATUS_COMPLETED))

    def test_no_schedule_is_copied_as_none(self):
        grp = self.big(job={'status': OD_JOB_STATUS_COMPLETED, 'completed_at': RAN})
        coll_id = self.post(grp.id, 'test_only').get_json()['id']
        job = OnDemandTestJob.query.filter_by(collection_id=coll_id).one()
        self.assertEqual((job.status, job.recurring), (OD_JOB_STATUS_COMPLETED, False))

    def test_the_channel_that_fills_the_listings_stays(self):
        grp = self.big()
        east, east_id, gid = self.chans[1], self.chans[1].id, grp.id
        # guide-listings-write-ok: seeding the pin a person made
        grp.guide_listings_provider_channel_id = east.provider_channel_id
        db.session.commit()
        shown = self.client.get(f'/api/channel-groups/{grp.id}/collection').get_json()
        self.assertEqual((shown['kind'], shown['moving'], shown['staying'], shown['kept_for_listings']),
                         ('test_only', 2, 2, 'East'))
        coll_id = self.post(gid, 'test_only').get_json()['id']
        self.assertNotIn(east_id, self.by_channel(coll_id))
        self.assertEqual(ChannelGroupMember.query.filter_by(group_id=gid).count(), 2)

    def test_the_wrong_move_is_refused(self):
        grp = self.big()
        only = self.group(self.channels('Solo'), name='Solo').id
        self.assertEqual(self.post(grp.id, 'all').status_code, 409)
        self.assertEqual(self.post(only, 'test_only').status_code, 409)
        self.assertEqual(ChannelCollection.query.count(), 0)


class OfferTests(Case):
    def offered(self, **kw):
        grp = self.group(self.channels('A', 'B', 'C'), name=f'G{ChannelGroup.query.count()}', **kw)
        return group_moves.offer(grp, kw.get('auto_rules', ()))

    def test_an_old_set_nothing_records_from_is_offered(self):
        self.assertEqual(self.offered(), 'all')

    def test_not_a_new_one(self):
        self.assertIsNone(self.offered(created_at=datetime.utcnow() - timedelta(days=6)))

    def test_not_one_whose_check_has_not_run(self):
        self.assertIsNone(self.offered(job={'status': OD_JOB_STATUS_SCHEDULED, 'recurring': True}))

    def test_not_one_a_person_set_up_to_record(self):
        for kw in ({'format_strategy': 'unmanaged'}, {'format_strategy': GROUP_FORMAT_MANUAL},
                   {'format_resolution': '1920x1080', 'format_fps': 60}, {'default_profile_id': 1},
                   {'guide_listings_provider_channel_id': 5}, {'health_score_sample_count': 1}):
            with self.subTest(kw):
                self.assertIsNone(self.offered(**kw))

    def test_not_one_with_a_recording_or_a_rule(self):
        a, = self.channels('Taped')
        grp = self.group([a], name='Taped')
        self.assertEqual(group_moves.offer(grp), 'all')
        self.assertIsNone(group_moves.offer(grp, ['Every race']))
        make_recording(channel=a, group_id=grp.id, status=REC_STATUS_COMPLETED)
        db.session.commit()
        self.assertIsNone(group_moves.offer(grp))

    def test_not_the_example_or_one_kept_by_hand(self):
        self.assertIsNone(self.offered(is_example=True))
        grp = self.group(self.channels('Kept'), name='Kept')
        self.assertIn(GROUP_WARNING_COLLECTION, GROUP_WARNING_KINDS)
        r = self.client.post(f'/api/channel-groups/{grp.id}/warnings', json={'warnings': {'collection': False}})
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(group_moves.offer(db.session.get(ChannelGroup, grp.id)))
        self.assertEqual(group_moves.movable(db.session.get(ChannelGroup, grp.id)), 'all', 'the menu still has it')

    def test_the_split_is_offered_while_most_are_only_tested(self):
        chans = self.channels('A', 'B', 'C', 'D')
        most = self.group(chans, name='Most', recording=True, disabled=[c.id for c in chans[1:]])
        self.assertEqual(group_moves.offer(most), 'test_only')
        half = self.group(chans, name='Half', recording=True, disabled=[c.id for c in chans[2:]])
        self.assertIsNone(group_moves.offer(half))
        self.assertEqual(group_moves.movable(half), 'test_only')

    def test_an_empty_one_has_no_move(self):
        self.assertIsNone(group_moves.movable(self.group([], name='Empty')))


if __name__ == '__main__':
    unittest.main()
