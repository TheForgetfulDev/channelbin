"""Channel collections (DESIGN-collections.md 5, dev/changelog/2260): a named set of channels
filled by a saved search, by hand, or both, and what putting one on the IPTV output as a
category does and does not change (DESIGN-collections.md 6, dev/changelog/2262).
What a collection holds after a refresh, the owner's answers a refresh never writes, the check's
targets and the per-channel Health check switch, teardown, the delete date, and migration 200
keeping every member id. No dev/docs/BUGS.md entry: a feature.
Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_channel_collections
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import make_account, make_channel, make_channel_test, make_group  # noqa: E402

import app.output_feed as feed  # noqa: E402
from app import channel_collections as cc, db, dynamic_categories as dc, output_arrangement  # noqa: E402
from app.database import (DYNAMIC_CHANGE_JOINED, DYNAMIC_CHANGE_LEFT, DYNAMIC_IN, DYNAMIC_NO_MATCH,  # noqa: E402
                          DYNAMIC_TRIGGER_SYNC, OD_JOB_STATUS_RUNNING, Channel, ChannelCollection,
                          ChannelTest, OnDemandTestJob, OutputCategory,
                          OutputCategoryChange, OutputCategoryChangeRow, OutputDynamicCategory, OutputDynamicMember,
                          detach_channel_references)
from app.output_arrangement import Refused  # noqa: E402

MOVIES = 'f.cat=Movies'


def coll_of(cat_id):
    """The id of the channel collection a category is built on."""
    return OutputDynamicCategory.query.filter_by(category_id=cat_id).one().collection_id


class _Case(unittest.TestCase):
    """One account with three channels in the provider's Movies category (Cinema, Action,
    Drama) and one in News."""

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.client = self.t.client
        self.addCleanup(self.t.cleanup)
        self.account = make_account('Acct')
        self.ids = {}
        for name, cat in (('Cinema', 'Movies'), ('Action', 'Movies'), ('Drama', 'Movies'), ('News', 'News')):
            self.ids[name] = make_channel(self.account, name=name, category_name=cat).id
        db.session.commit()
        output_arrangement.reconcile()

    def make(self, name='Films', params=MOVIES, channels=()):
        made = cc.make_collection(name, params, [self.ids[n] for n in channels])
        db.session.remove()
        return made['id']

    def members(self, coll_id):
        db.session.remove()
        rows = OutputDynamicMember.query.filter_by(collection_id=coll_id).all()
        names = {v: k for k, v in self.ids.items()}
        return {names[m.channel_id]: m for m in rows}

    def held(self, coll_id):
        return sorted(n for n, m in self.members(coll_id).items() if m.sent)

    def lines(self, coll_id):
        db.session.remove()
        return OutputCategoryChange.query.filter_by(collection_id=coll_id).order_by(OutputCategoryChange.id).all()

    def rows_of(self, line):
        return sorted((r.kind, r.name) for r in OutputCategoryChangeRow.query.filter_by(change_id=line.id))


class MakeTests(_Case):
    def test_a_search_fills_it_and_it_gets_one_check_and_one_history_line(self):
        coll_id = self.make()
        self.assertEqual(self.held(coll_id), ['Action', 'Cinema', 'Drama'])
        self.assertTrue(all(m.state == DYNAMIC_IN for m in self.members(coll_id).values()))
        job = OnDemandTestJob.query.filter_by(collection_id=coll_id).one()
        self.assertEqual(job.name, 'Films - health check')
        self.assertIsNone(job.group_id)
        self.assertTrue(job.recurring and job.recur_use_window)
        (line,) = self.lines(coll_id)
        self.assertEqual(self.rows_of(line), [(DYNAMIC_CHANGE_JOINED, n) for n in ('Action', 'Cinema', 'Drama')])

    def test_ticked_channels_make_one_filled_by_hand_with_no_search(self):
        coll_id = self.make('Picks', None, channels=('News', 'Drama'))
        self.assertIsNone(db.session.get(ChannelCollection, coll_id).search_params)
        self.assertEqual(self.held(coll_id), ['Drama', 'News'])
        self.assertTrue(all(m.added_at is not None for m in self.members(coll_id).values()))
        # A later refresh keeps them: nothing is searched for, and they were added by hand.
        cc.refresh([cc.of_collection(coll_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(self.held(coll_id), ['Drama', 'News'])

    def test_an_empty_one_is_made_and_holds_nothing(self):
        coll_id = self.make('Later', None)
        self.assertEqual(self.members(coll_id), {})
        self.assertEqual(self.lines(coll_id), [])
        self.assertIsNotNone(db.session.get(ChannelCollection, coll_id).refreshed_at)

    def test_a_name_is_needed_and_is_one_no_other_collection_has(self):
        self.make('Films')
        for bad in ('', '   ', 'films', 'x' * 256):
            with self.assertRaises(Refused, msg=bad):
                cc.make_collection(bad, MOVIES)
        self.assertEqual(ChannelCollection.query.count(), 1)
        self.assertEqual(OnDemandTestJob.query.filter(OnDemandTestJob.collection_id.isnot(None)).count(), 1)

    def test_a_search_a_collection_cannot_keep_is_refused_in_its_own_words(self):
        with self.assertRaises(Refused) as caught:
            cc.make_collection('All', 'grain=airings&q=news')
        self.assertIn('A channel collection is filled by a Channels search', caught.exception.message)
        self.assertEqual(ChannelCollection.query.count(), 0)

    def test_two_collections_over_one_search_each_hold_their_own_rows_on_the_output_or_not(self):
        cat_id = dc.make('On the output', MOVIES)['id']
        coll_id = self.make()
        db.session.remove()
        on_id = coll_of(cat_id)
        self.assertNotEqual(on_id, coll_id)
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=on_id).count(), 3)
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=coll_id).count(), 3)
        # One refresh of everything keeps both, each against its own rows.
        done = cc.refresh(None, DYNAMIC_TRIGGER_SYNC)
        self.assertEqual(set(done), {cc.of_collection(on_id), cc.of_collection(coll_id)})
        self.assertFalse(any(r.changed for r in done.values()))


class AnswersTests(_Case):
    def test_a_refresh_never_writes_added_left_out_or_the_switch(self):
        coll_id = self.make(channels=('News',))
        m = self.members(coll_id)
        cc.set_left_out(m['Cinema'].id, True, cc.OF_COLLECTION)
        cc.set_check_off(m['Action'].id, True)
        before = {n: (x.added_at, x.left_out_at, x.check_off_at) for n, x in self.members(coll_id).items()}
        self.assertIsNotNone(before['News'][0])
        self.assertIsNotNone(before['Cinema'][1])
        self.assertIsNotNone(before['Action'][2])
        # The search stops finding anything, then finds it all again.
        cc.set_collection_search(coll_id, 'f.cat=Nothing')
        cc.refresh([cc.of_collection(coll_id)], DYNAMIC_TRIGGER_SYNC)
        mid = self.members(coll_id)
        self.assertEqual(mid['Drama'].state, DYNAMIC_NO_MATCH)
        self.assertEqual(mid['News'].state, DYNAMIC_IN, 'added by hand: it stays whatever the search says')
        cc.set_collection_search(coll_id, MOVIES)
        after = {n: (x.added_at, x.left_out_at, x.check_off_at) for n, x in self.members(coll_id).items()}
        self.assertEqual(after, before)
        self.assertEqual(self.held(coll_id), ['Action', 'Drama', 'News'])

    def test_left_out_leaves_the_collection_and_put_back_returns_it_with_history(self):
        coll_id = self.make()
        member_id = self.members(coll_id)['Cinema'].id
        done = cc.set_left_out(member_id, True, cc.OF_COLLECTION)
        self.assertEqual(done['collection_id'], coll_id)
        self.assertEqual(self.held(coll_id), ['Action', 'Drama'])
        self.assertEqual(self.rows_of(self.lines(coll_id)[-1]), [(DYNAMIC_CHANGE_LEFT, 'Cinema')])
        cc.set_left_out(member_id, False, cc.OF_COLLECTION)
        self.assertEqual(self.held(coll_id), ['Action', 'Cinema', 'Drama'])

    def test_adding_a_channel_the_search_found_or_one_left_out_is_the_newer_answer(self):
        coll_id = self.make()
        member_id = self.members(coll_id)['Cinema'].id
        cc.set_left_out(member_id, True, cc.OF_COLLECTION)
        done = cc.add_channels(cc.of_collection(coll_id), [self.ids['Cinema'], self.ids['Action'], self.ids['News']])
        self.assertEqual((done['added'], done['already']), (3, 0))
        m = self.members(coll_id)
        self.assertEqual(m['Cinema'].id, member_id, 'its row is kept')
        self.assertIsNone(m['Cinema'].left_out_at)
        self.assertEqual(self.held(coll_id), ['Action', 'Cinema', 'Drama', 'News'])
        again = cc.add_channels(cc.of_collection(coll_id), [self.ids['News']])
        self.assertEqual((again['added'], again['already']), (0, 1))

    def test_a_collection_on_the_output_is_edited_as_any_other(self):
        """dev/changelog/2262: one kind of set. Leaving a channel out, and its Health check
        switch, are the collection's whether or not it is on the output."""
        cat_id = dc.make('Films', MOVIES)['id']
        db.session.remove()
        coll_id = coll_of(cat_id)
        member_id = self.members(coll_id)['Cinema'].id
        cc.set_left_out(member_id, True, cc.OF_COLLECTION)
        cc.set_check_off(self.members(coll_id)['Action'].id, True)
        self.assertEqual(self.held(coll_id), ['Action', 'Drama'])
        self.assertIsNotNone(self.members(coll_id)['Action'].check_off_at)
        with self.assertRaises(Refused) as caught:
            cc.set_left_out(999999, True, cc.OF_COLLECTION)
        self.assertEqual(caught.exception.status, 404)


class CheckTests(_Case):
    def test_the_check_lists_every_held_channel_and_skips_one_switched_off(self):
        coll_id = self.make()
        owner = cc.of_collection(coll_id)
        m = self.members(coll_id)
        cc.set_check_off(m['Action'].id, True)
        cc.set_left_out(m['Drama'].id, True, cc.OF_COLLECTION)
        channels, skipped = cc.check_targets(owner)
        self.assertEqual(sorted(ch.name for ch in channels), ['Action', 'Cinema'])
        self.assertEqual(skipped, {self.ids['Action']})
        self.assertEqual(cc.check_target_ids(owner), [self.ids['Cinema']])
        self.assertEqual(cc.check_target_count(owner), 1)
        self.assertEqual(self.held(coll_id), ['Action', 'Cinema'], 'switched off, it is still in the collection')

    def test_a_channel_names_the_collection_checks_that_test_it(self):
        coll_id = self.make()
        job = cc.check_job(cc.of_collection(coll_id))
        cinema = db.session.get(Channel, self.ids['Cinema'])
        self.assertEqual([j.id for j in cc.check_jobs_for_channel(cinema)], [job.id])
        cc.set_check_off(self.members(coll_id)['Cinema'].id, True)
        self.assertEqual(cc.check_jobs_for_channel(db.session.get(Channel, self.ids['Cinema'])), [])
        self.assertEqual(cc.check_jobs_for_channel(db.session.get(Channel, self.ids['News'])), [])


class CheckOwnerTests(_Case):
    """A collection is a check owner of its own kind (DESIGN-collections.md 8): what every
    reader of a check's owner is told about a collection's job."""

    def test_its_check_is_a_collections_and_names_tests_and_links_to_it(self):
        from app import check_owner
        coll_id = self.make()
        cc.set_check_off(self.members(coll_id)['Action'].id, True)
        job = cc.check_job(cc.of_collection(coll_id))
        self.assertEqual(check_owner.kind(job), check_owner.OWNER_COLLECTION)
        self.assertEqual(check_owner.owner_name(job), 'Films')
        self.assertEqual(check_owner.page(job), f'/channel-collections/{coll_id}')
        self.assertEqual(self.client.get(check_owner.page(job)).status_code, 200)
        channels, skipped = check_owner.target_lists(job)
        self.assertEqual(sorted(ch.name for ch in channels), ['Action', 'Cinema', 'Drama'])
        self.assertEqual(skipped, {self.ids['Action']})
        self.assertEqual(sorted(ch.name for ch in check_owner.run_channels(job)), ['Cinema', 'Drama'])
        self.assertEqual(sorted(check_owner.run_ids(job)), sorted([self.ids['Cinema'], self.ids['Drama']]))
        self.assertEqual(check_owner.run_count(job), 2)
        check_owner.touch(job)    # a collection keeps no date for its check: nothing to move, nothing raised

    def test_the_window_runs_it_after_the_groups_checks_on_the_output_or_not(self):
        from app import check_window
        coll_job = cc.check_job(cc.of_collection(self.make()))
        cat_job = dc.check_job(dc.make('On the output', MOVIES)['id'])
        self.assertEqual(check_window._after_groups(coll_job), 1)
        self.assertEqual(check_window._after_groups(cat_job), 1)

    def test_its_channels_are_not_edited_through_the_check(self):
        from app.routes.channel_tests import _editable_job_group_or_error
        job = cc.check_job(cc.of_collection(self.make()))
        with self.t.app.test_request_context():
            group, error = _editable_job_group_or_error(job)
        self.assertIsNone(group)
        self.assertEqual(error[1], 400)
        self.assertIn('channel collection', error[0].get_json()['error'])

    def test_its_page_counts_the_channels_its_check_tests(self):
        coll_id = self.make()
        cc.set_check_off(self.members(coll_id)['Action'].id, True)
        page = self.client.get(f'/channel-collections/{coll_id}?tab=settings').get_data(as_text=True)
        self.assertIn('2 channels,', page)
        self.assertIn('It skips 1 whose Health check switch is off.', page)


class RouteTests(_Case):
    def post(self, url, body=None):
        return self.client.post(url, json=body or {})

    def test_made_empty_then_filled_from_search_both_ways(self):
        made = self.post('/api/channel-collections', {'name': 'Racing'}).get_json()
        self.assertTrue(made['success'])
        self.assertEqual(made['fill_url'], f"/channels?coll={made['id']}")
        self.assertEqual(self.client.get(made['fill_url']).status_code, 200)
        added = self.post(f"/api/channel-collections/{made['id']}/channels", {'channel_ids': [self.ids['News']]}).get_json()
        self.assertEqual((added['added'], added['already']), (1, 0))
        saved = self.post(f"/api/channel-collections/{made['id']}/search", {'search': MOVIES}).get_json()
        self.assertEqual(saved['refresh']['joined'], 3)
        self.assertEqual(self.held(made['id']), ['Action', 'Cinema', 'Drama', 'News'])
        listed = self.client.get('/api/channel-collections').get_json()['collections']
        self.assertEqual([(c['name'], c['channels'], c['by_search']) for c in listed], [('Racing', 4, True)])

    def test_what_a_route_is_sent_is_checked_and_a_gone_collection_is_a_404(self):
        coll_id = self.make()
        member = self.members(coll_id)['Cinema'].id
        for url, body in (('/api/channel-collections', {'name': 5}),
                          ('/api/channel-collections', {'name': 'X', 'channel_ids': ['1']}),
                          (f'/api/channel-collections/{coll_id}', {}),
                          (f'/api/channel-collections/{coll_id}', {'delete_at': '2001-01-01T00:00:00Z'}),
                          (f'/api/channel-collections/{coll_id}/search', {}),
                          (f'/api/channel-collections/{coll_id}/channels', {'channel_ids': []}),
                          (f'/api/channel-collections/{coll_id}/groups', {'group_id': 'x'}),
                          (f'/api/channel-collections/members/{member}/left-out', {'left_out': 'yes'}),
                          (f'/api/channel-collections/members/{member}/health-check', {})):
            res = self.post(url, body)
            self.assertEqual(res.status_code, 400, (url, body))
            self.assertIn('error', res.get_json())
        for url in ('/api/channel-collections/9999/refresh', '/api/channel-collections/9999/search'):
            self.assertEqual(self.post(url, {'search': MOVIES}).status_code, 404, url)
        self.assertEqual(self.client.delete('/api/channel-collections/9999').status_code, 404)
        self.assertEqual(self.client.get('/channel-collections/9999').status_code, 404)

    def test_the_routes_serve_a_collection_that_is_on_the_output_too(self):
        cat_id = dc.make('On the output', MOVIES)['id']
        db.session.remove()
        coll_id = coll_of(cat_id)
        member = self.members(coll_id)['Cinema'].id
        res = self.post(f'/api/channel-collections/members/{member}/left-out', {'left_out': True})
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertIsNotNone(db.session.get(OutputDynamicMember, member).left_out_at)
        line = self.lines(coll_id)[0].id
        self.assertEqual(self.client.get(f'/api/channel-collections/changes/{line}').get_json()['total'], 3)
        self.assertEqual(self.client.get('/api/channel-collections/changes/999999').status_code, 404)

    def test_a_delete_date_is_set_moved_and_cleared_from_its_route(self):
        coll_id = self.make()
        when = (datetime.utcnow() + timedelta(days=2)).replace(microsecond=0)
        res = self.post(f'/api/channel-collections/{coll_id}', {'delete_at': f'{when.isoformat()}Z'})
        self.assertTrue(res.get_json()['moved'])
        db.session.remove()
        self.assertEqual(db.session.get(ChannelCollection, coll_id).delete_at, when)
        self.assertIn('Deletes ', self.client.get(f'/channel-collections/{coll_id}').get_data(as_text=True))
        self.post(f'/api/channel-collections/{coll_id}', {'delete_at': None})
        db.session.remove()
        self.assertIsNone(db.session.get(ChannelCollection, coll_id).delete_at)

    def test_an_edit_with_a_name_and_a_delete_date_is_refused_whole(self):
        """dev/docs/BUGS.md 2026-12-26: the name was saved, the date dropped, and the answer
        said the save worked."""
        coll_id = self.make()
        before = db.session.get(ChannelCollection, coll_id).name
        when = (datetime.utcnow() + timedelta(days=2)).replace(microsecond=0)
        res = self.post(f'/api/channel-collections/{coll_id}',
                        {'name': 'Another name', 'delete_at': f'{when.isoformat()}Z'})
        self.assertEqual(res.status_code, 400, res.get_json())
        self.assertIn('one at a time', res.get_json()['error'])
        db.session.remove()
        coll = db.session.get(ChannelCollection, coll_id)
        self.assertEqual((coll.name, coll.delete_at), (before, None))


class TeardownTests(_Case):
    def test_deleting_a_collection_takes_its_members_history_and_check(self):
        keep = self.make('Keep')
        coll_id = self.make('Gone')
        gone_lines = [line.id for line in self.lines(coll_id)]
        self.assertEqual(OutputCategoryChangeRow.query.filter(OutputCategoryChangeRow.change_id.in_(gone_lines)).count(), 3)
        job_id = OnDemandTestJob.query.filter_by(collection_id=coll_id).one().id
        make_channel_test(db.session.get(Channel, self.ids['Cinema']), job_id=job_id)
        db.session.commit()
        done = cc.delete_collection(coll_id)
        self.assertEqual(done['channels'], 3)
        db.session.remove()
        self.assertIsNone(db.session.get(ChannelCollection, coll_id))
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=coll_id).count(), 0)
        self.assertEqual(OutputCategoryChange.query.filter_by(collection_id=coll_id).count(), 0)
        self.assertEqual(OnDemandTestJob.query.filter_by(collection_id=coll_id).count(), 0)
        self.assertEqual(OutputCategoryChangeRow.query.filter(OutputCategoryChangeRow.change_id.in_(gone_lines)).count(), 0)
        self.assertEqual(ChannelTest.query.filter_by(job_id=job_id).count(), 0)
        self.assertEqual(self.held(keep), ['Action', 'Cinema', 'Drama'])
        self.assertEqual(len(self.lines(keep)), 1)
        with self.assertRaises(Refused):
            cc.delete_collection(coll_id)

    def test_one_whose_check_is_running_is_not_deleted_by_hand_or_by_its_date(self):
        coll_id = self.make()
        job = OnDemandTestJob.query.filter_by(collection_id=coll_id).one()
        job.status = OD_JOB_STATUS_RUNNING
        db.session.get(ChannelCollection, coll_id).delete_at = datetime.utcnow() - timedelta(hours=1)
        db.session.commit()
        self.assertEqual(self.client.delete(f'/api/channel-collections/{coll_id}').status_code, 409)
        self.assertEqual(cc.delete_due(datetime.utcnow())['waiting'], [coll_id])
        db.session.remove()
        self.assertEqual(self.held(coll_id), ['Action', 'Cinema', 'Drama'])

    def test_a_deleted_channel_leaves_with_a_history_line(self):
        coll_id = self.make()
        detach_channel_references([self.ids['Cinema']])
        Channel.query.filter(Channel.id == self.ids['Cinema']).delete(synchronize_session=False)
        db.session.commit()
        db.session.remove()
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=coll_id).count(), 2)
        line = self.lines(coll_id)[-1]
        self.assertEqual([(r.kind, r.name, r.reason) for r in OutputCategoryChangeRow.query.filter_by(change_id=line.id)],
                         [(DYNAMIC_CHANGE_LEFT, 'Cinema', cc.REASON_DELETED)])

    def test_a_delete_date_that_has_come_deletes_it_and_one_still_ahead_does_not(self):
        due, later, never = self.make('Due'), self.make('Later'), self.make('Never')
        now = datetime.utcnow()
        cc.set_delete_at(due, now - timedelta(minutes=1))
        cc.set_delete_at(later, now + timedelta(days=1))
        out = cc.delete_due(now)
        self.assertEqual(out, {'deleted': [due], 'waiting': [], 'failed': []})
        db.session.remove()
        self.assertEqual(sorted(c.name for c in ChannelCollection.query.all()), ['Later', 'Never'])
        self.assertIsNotNone(db.session.get(ChannelCollection, never))

    def test_renaming_follows_to_the_check_and_keeps_names_apart(self):
        a = self.make('One')
        self.make('Two')
        self.assertEqual(cc.rename_collection(a, '  Uno  ')['name'], 'Uno')
        self.assertEqual(cc.check_job(cc.of_collection(a)).name, 'Uno - health check')
        with self.assertRaises(Refused):
            cc.rename_collection(a, 'two')
        self.assertEqual(cc.rename_collection(a, 'UNO')['name'], 'UNO', 'its own name in another case is no clash')


class GroupMemberTests(_Case):
    """A collection and channel groups: "Pair" (Cinema and Action) records, "Idle" (Drama
    alone) records nothing."""

    FOLDED = 'f.cat=Movies&standing=shownoepg&standing=showuntested'

    def setUp(self):
        super().setUp()
        pair = make_group('Pair', [db.session.get(Channel, self.ids[n]) for n in ('Cinema', 'Action')], in_guide=False)
        idle = make_group('Idle', [db.session.get(Channel, self.ids['Drama'])], in_guide=False, recording=False)
        self.group_id, self.idle_id = pair.id, idle.id
        db.session.commit()
        output_arrangement.reconcile()

    def group_member(self, coll_id, group_id=None):
        db.session.remove()
        return OutputDynamicMember.query.filter_by(collection_id=coll_id, group_id=group_id or self.group_id).first()

    def channel_member(self, coll_id, name):
        db.session.remove()
        return next(m for m in OutputDynamicMember.query.filter_by(collection_id=coll_id)
                    if m.group_id is None and m.channel_id == self.ids[name])

    def test_its_search_takes_in_a_group_that_records_and_the_channels_of_one_that_does_not(self):
        coll_id = self.make(params=self.FOLDED)
        self.assertIsNotNone(self.group_member(coll_id))
        self.assertIsNone(self.group_member(coll_id, self.idle_id))
        self.assertIsNotNone(self.channel_member(coll_id, 'Drama'))
        owner = cc.of_collection(coll_id)
        self.assertIn(self.ids['Drama'], cc.check_target_ids(owner))
        self.assertEqual(len(cc.check_target_ids(owner)), 2)

    def test_a_group_is_added_by_hand_switched_off_and_taken_out_through_its_own_routes(self):
        coll_id = self.make('Hand', None)
        res = self.client.post(f'/api/channel-collections/{coll_id}/groups', json={'group_id': self.group_id})
        self.assertEqual(res.status_code, 200, res.get_json())
        member = self.group_member(coll_id)
        self.assertIsNotNone(member.added_at)
        member_id = member.id
        owner = cc.of_collection(coll_id)
        self.assertEqual(len(set(cc.check_target_ids(owner)) & {self.ids['Cinema'], self.ids['Action']}), 1)
        self.client.post(f'/api/channel-collections/members/{member_id}/health-check', json={'on': False})
        self.assertIsNotNone(self.group_member(coll_id).check_off_at)
        self.assertEqual(cc.check_target_ids(owner), [])
        self.assertEqual(self.client.post(f'/api/channel-collections/members/{member_id}/taken-out', json={}).status_code, 200)
        left = self.group_member(coll_id)
        self.assertEqual((left.added_at, left.state, left.sent), (None, DYNAMIC_NO_MATCH, False))

    def test_a_channel_switched_off_that_a_checked_group_plays_from_is_tested_and_counted_once(self):
        coll_id = self.make('Hand', None, channels=('Cinema', 'Action'))
        cc.add_group(cc.of_collection(coll_id), self.group_id)
        for name in ('Cinema', 'Action'):
            cc.set_check_off(self.channel_member(coll_id, name).id, True)
        db.session.remove()
        owner = cc.of_collection(coll_id)
        channels, skipped = cc.check_targets(owner)
        run = {ch.id for ch in channels} - skipped
        self.assertEqual(run, set(cc.check_target_ids(owner)))
        self.assertEqual(len(run), 1)


class NotOnTheOutputTests(_Case):
    """A collection is not on the IPTV output until it is put there (found by the fresh-context
    review, dev/changelog/2260; the rule since dev/changelog/2262 is "has a category")."""

    def test_a_feed_id_built_on_its_member_plays_nothing_and_is_in_no_list(self):
        coll_id = self.make()
        member = self.members(coll_id)['Cinema']
        self.assertTrue(member.sent)
        fid = feed.feed_id_for_dynamic(member.id)
        self.assertIsNone(feed.resolve_play(fid))
        self.assertIsNone(dc.output_member(member.id))
        self.assertIsNone(feed.logo_channel(self.ids['Cinema']))
        res = self.client.post(f'/api/iptv-output/arrange/members/{member.id}/on-output', json={'on': False})
        self.assertEqual(res.status_code, 404)
        self.assertIsNone(db.session.get(OutputDynamicMember, member.id).output_off_at)
        # With another collection on the output, the output's list reads only that one's rows.
        cat_id = dc.make('On the output', MOVIES)['id']
        db.session.remove()
        sent = {m.id for m in OutputDynamicMember.query.filter(dc.sent_filter())}
        self.assertEqual(sent, {m.id for m in OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id))})
        self.assertIsNotNone(feed.logo_channel(self.ids['Cinema']))


class OnTheOutputTests(_Case):
    """Putting a collection on the IPTV output and taking it off (DESIGN-collections.md 6, D12,
    D20, dev/changelog/2262)."""

    def post(self, url, body):
        return self.client.post(url, json=body)

    def sent_ids(self):
        db.session.remove()
        return sorted(m.id for m in OutputDynamicMember.query.filter(dc.sent_filter()))

    def test_putting_it_on_and_taking_it_off_changes_no_member_and_keeps_every_id(self):
        coll_id = self.make()
        before = sorted((m.id, m.state, m.sent) for m in self.members(coll_id).values())
        lines = len(self.lines(coll_id))
        job_id = cc.check_job(cc.of_collection(coll_id)).id
        res = self.post(f'/api/channel-collections/{coll_id}/output', {'on': True})
        self.assertEqual(res.status_code, 200, res.get_json())
        cat_id = res.get_json()['id']
        self.assertEqual((res.get_json()['name'], res.get_json()['follows']), ('Films', True))
        self.assertEqual(res.get_json()['url'], f'/iptv-output/arrange/{cat_id}')
        self.assertEqual(self.sent_ids(), [m[0] for m in before])
        self.assertEqual(sorted((m.id, m.state, m.sent) for m in self.members(coll_id).values()), before)
        self.assertEqual(self.post(f'/api/channel-collections/{coll_id}/output', {'on': True}).status_code, 409)
        off = self.post(f'/api/channel-collections/{coll_id}/output', {'on': False})
        self.assertEqual((off.status_code, off.get_json()['category'], off.get_json()['channels']), (200, 'Films', 3))
        self.assertEqual(self.sent_ids(), [])
        self.assertIsNone(db.session.get(OutputCategory, cat_id))
        self.assertEqual(sorted((m.id, m.state, m.sent) for m in self.members(coll_id).values()), before)
        self.assertEqual(len(self.lines(coll_id)), lines)
        self.assertEqual(cc.check_job(cc.of_collection(coll_id)).id, job_id)
        self.assertEqual(self.post(f'/api/channel-collections/{coll_id}/output', {'on': False}).status_code, 404)
        self.assertEqual(self.post(f'/api/channel-collections/{coll_id}/output', {'on': 'yes'}).status_code, 400)
        self.assertEqual(self.post('/api/channel-collections/999999/output', {'on': True}).status_code, 404)

    def test_the_bar_is_the_categorys_and_holds_channels_back_without_taking_them_out(self):
        coll_id = self.make()
        cat_id = dc.put_on_output(coll_id)['id']
        make_channel_test(db.session.get(Channel, self.ids['Cinema']), status='COMPLETED')
        db.session.commit()
        dc.set_bar(cat_id, True, None, None)
        states = {n: m.state for n, m in self.members(coll_id).items()}
        self.assertEqual(states['Cinema'], DYNAMIC_IN)
        self.assertEqual({states['Action'], states['Drama']}, {'waiting'})
        self.assertEqual(len(self.sent_ids()), 1)
        # Held back from players, they are still in the collection: its page and its check.
        html = self.client.get(f'/channel-collections/{coll_id}').get_data(as_text=True)
        self.assertIn('3 channels', html)
        self.assertEqual(cc.check_target_count(cc.of_collection(coll_id)), 3)
        listed = self.client.get('/api/channel-collections').get_json()['collections']
        self.assertEqual([(c['channels'], c['category']) for c in listed if c['id'] == coll_id], [(3, 'Films')])
        # Off the output there is no bar: every one of them is in again.
        dc.take_off_output(coll_id)
        self.assertEqual({m.state for m in self.members(coll_id).values()}, {DYNAMIC_IN})

    def test_the_switch_goes_with_the_category_and_no_refresh_writes_it(self):
        coll_id = self.make()
        dc.put_on_output(coll_id)
        member_id = self.members(coll_id)['Action'].id
        dc.set_output_off(member_id, True)
        cc.refresh([cc.of_collection(coll_id)], DYNAMIC_TRIGGER_SYNC)
        self.assertIsNotNone(self.members(coll_id)['Action'].output_off_at)
        self.assertNotIn(member_id, self.sent_ids())
        self.assertEqual(self.held(coll_id), ['Action', 'Cinema', 'Drama'], 'it is still in the collection')
        dc.take_off_output(coll_id)
        self.assertIsNone(self.members(coll_id)['Action'].output_off_at)
        dc.put_on_output(coll_id)
        self.assertIn(member_id, self.sent_ids())

    def test_the_category_takes_the_collections_name_until_it_is_given_one_of_its_own(self):
        coll_id = self.make()
        cat_id = dc.put_on_output(coll_id)['id']
        name = lambda: (db.session.remove(), db.session.get(OutputCategory, cat_id).name)[1]   # noqa: E731
        cc.rename_collection(coll_id, 'Movie night')
        self.assertEqual(name(), 'Movie night')
        res = self.post(f'/api/iptv-output/arrange/categories/{cat_id}/name', {'name': 'Late films'})
        self.assertEqual(res.status_code, 200, res.get_json())
        cc.rename_collection(coll_id, 'Weekend')
        self.assertEqual(name(), 'Late films')
        res = self.post(f'/api/iptv-output/arrange/categories/{cat_id}/name', {'follows': True})
        self.assertEqual((res.status_code, res.get_json()['name']), (200, 'Weekend'))
        cc.rename_collection(coll_id, 'Sunday')
        self.assertEqual(name(), 'Sunday')

    def test_a_followed_name_is_held_to_a_category_names_rules(self):
        """Found by the fresh-context review (dev/changelog/2262): a collection's name may hold
        a double quote and 255 characters, and a category's, which goes into the playlist an
        IPTV player reads inside double quotes, neither."""
        coll_id = self.make()
        cat_id = dc.put_on_output(coll_id)['id']
        for bad in ('Sky "HD"', 'x' * 150):
            with self.assertRaises(Refused) as caught:
                cc.rename_collection(coll_id, bad)
            self.assertIn('name of its own', caught.exception.message)
            db.session.remove()
            self.assertEqual(db.session.get(ChannelCollection, coll_id).name, 'Films')
            self.assertEqual(db.session.get(OutputCategory, cat_id).name, 'Films')
        # With a name of its own the category does not follow, so the collection may take it,
        # and the category then cannot go back to following it.
        output_arrangement.rename_category(cat_id, 'Mine')
        cc.rename_collection(coll_id, 'Sky "HD"')
        with self.assertRaises(Refused):
            dc.set_name_follows(cat_id)
        db.session.remove()
        self.assertEqual(db.session.get(OutputCategory, cat_id).name, 'Mine')
        self.assertFalse(OutputDynamicCategory.query.filter_by(category_id=cat_id).one().name_follows)
        # And such a collection is not put on the output under its own name.
        other = self.make('Late "films"')
        with self.assertRaises(Refused):
            dc.put_on_output(other)
        self.assertEqual(dc.put_on_output(other, 'Late films')['name'], 'Late films')

    def test_a_bars_verdict_is_not_read_once_the_category_is_gone(self):
        """Found by the fresh-context review (dev/changelog/2262): taking a category off while
        the refresh has to wait leaves its bar's verdicts on the rows for a while."""
        coll_id = self.make()
        cat_id = dc.put_on_output(coll_id)['id']
        dc.set_bar(cat_id, True, None, None)
        from app import admission
        ticket = admission.try_start(admission.KIND_SYNC, 'Account 1')
        self.addCleanup(admission.release, ticket)
        from unittest import mock
        with mock.patch('app.scheduler.queue_output_categories_refresh'):
            output_arrangement.delete_category(cat_id)
        self.assertIn('waiting', {m.state for m in self.members(coll_id).values()})
        html = self.client.get(f'/channel-collections/{coll_id}').get_data(as_text=True)
        self.assertNotIn('IPTV players are not sent it', html)

    def test_a_rename_that_would_give_two_categories_one_name_is_refused_whole(self):
        coll_id = self.make()
        cat_id = dc.put_on_output(coll_id)['id']
        output_arrangement.make_category('Taken')
        with self.assertRaises(Refused) as caught:
            cc.rename_collection(coll_id, 'Taken')
        self.assertIn('Taken', caught.exception.message)
        self.assertIn('name of its own', caught.exception.message)
        db.session.remove()
        self.assertEqual(db.session.get(ChannelCollection, coll_id).name, 'Films')
        self.assertEqual(db.session.get(OutputCategory, cat_id).name, 'Films')
        # With a name of its own the category does not follow, so the rename goes through.
        output_arrangement.rename_category(cat_id, 'Mine')
        cc.rename_collection(coll_id, 'Taken')
        db.session.remove()
        self.assertEqual(db.session.get(OutputCategory, cat_id).name, 'Mine')

    def test_deleting_one_that_is_on_the_output_asks_first_and_names_the_category(self):
        coll_id = self.make()
        cat_id = dc.put_on_output(coll_id, 'Late films')['id']
        res = self.client.delete(f'/api/channel-collections/{coll_id}')
        self.assertEqual(res.status_code, 409)
        self.assertIn('"Late films"', res.get_json()['error'])
        db.session.remove()
        self.assertIsNotNone(db.session.get(ChannelCollection, coll_id))
        self.assertIsNotNone(db.session.get(OutputCategory, cat_id))
        res = self.client.delete(f'/api/channel-collections/{coll_id}', json={'off_output': True})
        self.assertEqual(res.status_code, 200, res.get_json())
        db.session.remove()
        self.assertIsNone(db.session.get(ChannelCollection, coll_id))
        self.assertIsNone(db.session.get(OutputCategory, cat_id))
        self.assertEqual(OutputDynamicCategory.query.count(), 0)
        self.assertEqual(OutputDynamicMember.query.count(), 0)

    def test_its_delete_date_takes_it_off_the_output_with_it(self):
        coll_id = self.make()
        cat_id = dc.put_on_output(coll_id)['id']
        cc.set_delete_at(coll_id, datetime.utcnow() - timedelta(minutes=1))
        cc.delete_due(datetime.utcnow())
        db.session.remove()
        self.assertIsNone(db.session.get(ChannelCollection, coll_id))
        self.assertIsNone(db.session.get(OutputCategory, cat_id))

    def test_search_makes_one_and_puts_it_on_the_output_in_one_go(self):
        res = self.post('/api/channel-collections', {'name': 'Films', 'search': MOVIES, 'on_output': True})
        self.assertEqual(res.status_code, 200, res.get_json())
        body = res.get_json()
        self.assertEqual(body['category']['name'], 'Films')
        self.assertEqual(body['category']['url'], f"/iptv-output/arrange/{body['category']['id']}")
        self.assertEqual(len(self.sent_ids()), 3)
        # A name a category already has is refused before anything is made.
        output_arrangement.make_category('Taken')
        res = self.post('/api/channel-collections', {'name': 'Taken', 'search': MOVIES, 'on_output': True})
        self.assertEqual(res.status_code, 409)
        self.assertEqual(ChannelCollection.query.filter_by(name='Taken').count(), 0)
        plain = self.post('/api/channel-collections', {'name': 'Taken', 'search': MOVIES})
        self.assertEqual(plain.status_code, 200)
        self.assertNotIn('category', plain.get_json())

    def test_its_pages_say_where_it_is_used(self):
        coll_id = self.make()
        html = self.client.get(f'/channel-collections/{coll_id}?tab=settings').get_data(as_text=True)
        self.assertIn('id="cl-used"', html)
        self.assertIn('Put it on the IPTV output', html)
        cat_id = dc.put_on_output(coll_id, 'Late films')['id']
        html = self.client.get(f'/channel-collections/{coll_id}?tab=settings').get_data(as_text=True)
        self.assertIn(f'href="/iptv-output/arrange/{cat_id}"', html)
        self.assertIn('Late films', html)
        listed = self.client.get('/channel-collections').get_data(as_text=True)
        self.assertIn('On the IPTV output', listed)
        self.assertIn(f'/iptv-output/arrange/{cat_id}', listed)


class MigrationTests(unittest.TestCase):
    OLD = """
        CREATE TABLE output_dynamic_members (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL REFERENCES output_categories (id),
            provider_channel_id INTEGER, group_id INTEGER, state VARCHAR(16) NOT NULL,
            reason VARCHAR(255), state_since DATETIME NOT NULL, first_matched_at DATETIME NOT NULL,
            last_matched_at DATETIME, left_out_at DATETIME, sent BOOLEAN NOT NULL DEFAULT 0, added_at DATETIME,
            CONSTRAINT uq_output_dynamic_member_provider_channel UNIQUE (category_id, provider_channel_id),
            CONSTRAINT uq_output_dynamic_member_group UNIQUE (category_id, group_id));
        CREATE INDEX ix_output_dynamic_members_provider_channel ON output_dynamic_members (provider_channel_id);
        CREATE TABLE output_category_changes (
            id INTEGER NOT NULL PRIMARY KEY, category_id INTEGER NOT NULL REFERENCES output_categories (id),
            at DATETIME NOT NULL, "trigger" VARCHAR(16) NOT NULL, trigger_label VARCHAR(255),
            joined INTEGER NOT NULL DEFAULT 0, "left" INTEGER NOT NULL DEFAULT 0,
            new_waiting INTEGER NOT NULL DEFAULT 0, no_longer_match INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX ix_output_category_changes_category_at ON output_category_changes (category_id, at);
        CREATE TABLE on_demand_test_jobs (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE output_category_change_rows (id INTEGER PRIMARY KEY,
            change_id INTEGER NOT NULL REFERENCES output_category_changes (id));
    """

    def test_migration_200_keeps_every_member_id_and_the_high_water_mark_and_runs_twice(self):
        from app.migrations import _m200_channel_collections
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, 'm.db'))
            cur = conn.cursor()
            cur.executescript(self.OLD)
            for i in (3, 7, 12):
                cur.execute('INSERT INTO output_dynamic_members (id, category_id, provider_channel_id, state, '
                            "state_since, first_matched_at, sent, left_out_at) VALUES (?, 5, ?, 'in', 'a', 'b', 1, ?)",
                            (i, 100 + i, 'x' if i == 7 else None))
            # A row deleted after 12 was issued: its id must never come back.
            cur.execute("INSERT INTO output_dynamic_members (id, category_id, group_id, state, state_since, "
                        "first_matched_at) VALUES (40, 5, 9, 'in', 'a', 'b')")
            cur.execute('DELETE FROM output_dynamic_members WHERE id = 40')
            cur.execute("INSERT INTO output_category_changes (id, category_id, at, \"trigger\", joined) "
                        "VALUES (2, 5, 'now', 'sync', 3)")
            conn.commit()
            before = cur.execute('SELECT id, category_id, provider_channel_id, state, sent, left_out_at '
                                 'FROM output_dynamic_members ORDER BY id').fetchall()
            _m200_channel_collections(conn, cur)
            _m200_channel_collections(conn, cur)
            after = cur.execute('SELECT id, category_id, provider_channel_id, state, sent, left_out_at '
                                'FROM output_dynamic_members ORDER BY id').fetchall()
            self.assertEqual(after, before)
            self.assertEqual([r[0] for r in after], [3, 7, 12])
            self.assertEqual(cur.execute("SELECT seq FROM sqlite_sequence WHERE name = 'output_dynamic_members'").fetchone(), (40,))
            # A collection's row can be stored now, and takes an id above every one ever issued.
            cur.execute("INSERT INTO output_dynamic_members (collection_id, provider_channel_id, state, state_since, "
                        "first_matched_at) VALUES (1, 103, 'in', 'a', 'b')")
            self.assertEqual(cur.lastrowid, 41)
            self.assertEqual(cur.execute('SELECT id, category_id, collection_id, joined FROM output_category_changes').fetchall(),
                             [(2, 5, None, 3)])
            # As this step leaves them: migration 201 takes category_id away and adds the switch.
            for model, later in ((OutputDynamicMember, {'output_off_at'}), (OutputCategoryChange, set())):
                have = {r[1] for r in cur.execute(f'PRAGMA table_info({model.__tablename__})')}
                self.assertEqual(have, {c.name for c in model.__table__.columns} - later | {'category_id'},
                                 model.__tablename__)
            tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertFalse({t for t in tables if t.endswith('_m200')})
            # No other table's reference was rewritten to the temporary name (a history row's
            # change_id was, when the step renamed the live table away, dev/changelog/2260).
            self.assertEqual([r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE sql LIKE '%m200%'")], [])
            self.assertIn('REFERENCES output_category_changes (id)', cur.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'output_category_change_rows'").fetchone()[0])
            indexes = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertLessEqual({'ix_output_dynamic_members_provider_channel', 'ix_output_category_changes_category_at',
                                  'ix_output_category_changes_collection_at', 'uq_on_demand_test_jobs_collection'}, indexes)
            self.assertIn('collection_id', {r[1] for r in cur.execute('PRAGMA table_info(on_demand_test_jobs)')})
            conn.close()


if __name__ == '__main__':
    unittest.main()
