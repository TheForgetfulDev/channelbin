"""A dynamic IPTV output category's bar and its health check (DESIGN-output-feed.md 17.7, 17.8,
dev/changelog/1871): judging each match against the bar, what the refresh writes when a check
moves a channel across it, the category's own OnDemandTestJob (made, renamed and deleted with
it), its targets and their order, its place in the maintenance window, and the page.
No dev/docs/BUGS.md entry: a feature. Throwaway temp SQLite DB - never the live dvr.db.

  python3 -m unittest tests.test_dynamic_category_checks
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import channel_collections as cc  # noqa: E402

from tests.support.seed import make_channel, make_channel_test, make_test_job  # noqa: E402
from tests.test_dynamic_categories import _Case, USER, PASS, coll_of  # noqa: E402,F401

from app import check_owner, check_window, db, dynamic_categories as dc, output_arrangement  # noqa: E402
from app.database import (DYNAMIC_CHANGE_HELD, DYNAMIC_CHANGE_UNDER,  # noqa: E402
                          DYNAMIC_CHANGE_WAITING, DYNAMIC_IN, DYNAMIC_TRIGGER_CHECK, DYNAMIC_TRIGGER_SYNC,
                          DYNAMIC_UNDER_BAR, DYNAMIC_WAITING, OD_JOB_STATUS_QUEUED, OD_JOB_STATUS_RUNNING,
                          OD_JOB_STATUS_SCHEDULED, TEST_STATUS_CANCELLED, TEST_STATUS_COMPLETED,
                          TEST_STATUS_FAILED, Channel, ChannelTest, OnDemandTestJob,
                          OutputCategory, OutputDynamicCategory, OutputDynamicMember)

NOW = datetime(2026, 12, 3, 12, 0)



class _T:
    """A stand-in for a ChannelTest row, for judge()."""
    def __init__(self, status=TEST_STATUS_COMPLETED, resolution='1920x1080', ended=NOW):
        self.status, self.resolution, self.test_ended_at = status, resolution, ended


class JudgeTests(unittest.TestCase):
    """judge() alone: every part, every state, and which reason is stored."""

    def test_no_bar_is_in_whatever_the_checks_say(self):
        v = dc.judge(dc.Bar(), False, 0, None, None)
        self.assertEqual((v.state, v.reason, v.misses), (DYNAMIC_IN, None, {}))

    def test_never_checked_waits_and_is_never_under(self):
        for bar in (dc.Bar(alive=True), dc.Bar(min_score=60), dc.Bar(min_height=1080)):
            v = dc.judge(bar, True, 10, None, None)
            self.assertEqual((v.state, v.reason), (DYNAMIC_WAITING, dc.REASON_NEVER_CHECKED), bar)

    def test_checks_switched_off_waits_with_that_reason_even_with_a_passing_check(self):
        v = dc.judge(dc.Bar(alive=True), False, 90, _T(), _T())
        self.assertEqual((v.state, v.reason), (DYNAMIC_WAITING, dc.REASON_CHECKS_OFF))

    def test_alive_part(self):
        bar = dc.Bar(alive=True)
        self.assertEqual(dc.judge(bar, True, 0, _T(), _T()).state, DYNAMIC_IN)
        v = dc.judge(bar, True, 90, _T(TEST_STATUS_FAILED), _T())
        self.assertEqual((v.state, v.reason), (DYNAMIC_UNDER_BAR, dc.REASON_FAILED_CHECK))
        self.assertEqual(list(v.misses), [dc.PART_ALIVE])

    def test_score_part_is_at_least(self):
        bar = dc.Bar(min_score=60)
        self.assertEqual(dc.judge(bar, True, 60, _T(), None).state, DYNAMIC_IN)
        v = dc.judge(bar, True, 41, _T(), None)
        self.assertEqual((v.state, v.reason), (DYNAMIC_UNDER_BAR, 'Score 41, the bar is 60'))

    def test_picture_part_reads_the_latest_passing_check(self):
        bar = dc.Bar(min_height=1080)
        self.assertEqual(dc.judge(bar, True, 0, _T(), _T(resolution='1920x1080')).state, DYNAMIC_IN)
        self.assertEqual(dc.judge(bar, True, 0, _T(), _T(resolution='3840x2160')).state, DYNAMIC_IN)
        v = dc.judge(bar, True, 0, _T(), _T(resolution='1280x720'))
        self.assertEqual((v.state, v.reason), (DYNAMIC_UNDER_BAR, '720p, the bar is 1080p'))
        # Its latest check failed and measured no picture: the one that passed before it counts.
        v = dc.judge(bar, True, 0, _T(TEST_STATUS_FAILED, resolution=None), _T(resolution='1280x720'))
        self.assertEqual(v.state, DYNAMIC_UNDER_BAR)

    def test_a_picture_no_passing_check_measured_waits(self):
        v = dc.judge(dc.Bar(min_height=720), True, 0, _T(TEST_STATUS_FAILED, resolution=None), None)
        self.assertEqual((v.state, v.reason), (DYNAMIC_WAITING, dc.REASON_NO_PICTURE))

    def test_under_two_parts_stores_the_first_and_keeps_both(self):
        bar = dc.Bar(alive=True, min_score=60, min_height=1080)
        v = dc.judge(bar, True, 10, _T(TEST_STATUS_FAILED), _T(resolution='1280x720'))
        self.assertEqual(v.reason, dc.REASON_FAILED_CHECK)
        self.assertEqual(list(v.misses), [dc.PART_ALIVE, dc.PART_SCORE, dc.PART_PICTURE])

    def test_bar_of_ignores_a_height_a_bar_cannot_ask_for(self):
        dyn = OutputDynamicCategory(bar_alive=False, bar_min_score=None, bar_min_height=999)
        self.assertFalse(dc.bar_of(dyn).set)


class _BarCase(_Case):
    def check(self, name, status=TEST_STATUS_COMPLETED, ago_minutes=10, **kw):
        ch = db.session.get(Channel, self.ids[name])
        ended = datetime.utcnow() - timedelta(minutes=ago_minutes)
        kw.setdefault('resolution', '1920x1080' if status == TEST_STATUS_COMPLETED else None)
        t = make_channel_test(ch, status=status, test_started_at=ended - timedelta(seconds=30),
                              test_ended_at=ended, **kw)
        db.session.commit()
        return t

    def states(self, cat_id):
        db.session.remove()
        return {name: self.member(cat_id, name).state for name in ('Cinema', 'Action', 'Drama')}

    def score(self, name, value):
        db.session.get(Channel, self.ids[name]).health_score = value
        db.session.commit()


class RefreshWithABarTests(_BarCase):
    def test_setting_a_bar_moves_never_checked_channels_out_and_says_why(self):
        cat_id = self.make()
        self.assertEqual(self.names().count('Cinema'), 1)
        self.check('Cinema')
        self.check('Action', TEST_STATUS_FAILED)
        done = dc.set_bar(cat_id, True, None, None)
        self.assertEqual((done['refresh']['left'], done['refresh']['held']), (0, 2))
        self.assertEqual(self.states(cat_id), {'Cinema': DYNAMIC_IN, 'Action': DYNAMIC_UNDER_BAR,
                                               'Drama': DYNAMIC_WAITING})
        self.assertEqual(self.member(cat_id, 'Drama').reason, dc.REASON_NEVER_CHECKED)
        self.assertEqual(self.member(cat_id, 'Action').reason, dc.REASON_FAILED_CHECK)
        self.assertEqual(self.names(), ['News', 'Cinema'])
        line = self.lines(cat_id)[-1]
        self.assertEqual((line.joined, line.left, line.new_waiting), (0, 0, 0))
        rows = self.rows_of(line)
        self.assertEqual([(k, n) for k, n, _r in rows], [(DYNAMIC_CHANGE_HELD, 'Action'), (DYNAMIC_CHANGE_HELD, 'Drama')])
        self.assertEqual(rows[1][2], dc.REASON_NEVER_CHECKED)
        self.assertEqual(self.history_counts(cat_id), ['2 held back by the bar'])
        # Each count on the line opens exactly those channels in Search.
        self.assertEqual(self.found(line.id, DYNAMIC_CHANGE_HELD), ['Action', 'Drama'])

    def history_counts(self, cat_id):
        from app import output_arrangement_view as view
        with self.t.app.test_request_context():
            lines = view.history_view(dc.owner_of_category(cat_id), {'tz': None, 'h24': False})['lines']
        return [c['text'] for c in lines[0]['counts']]

    def found(self, line_id, kind):
        from werkzeug.datastructures import MultiDict
        from app.channel_search import SearchState, catchange_url_params, search
        state = SearchState.from_params(MultiDict(catchange_url_params(line_id, kind)))
        return sorted(ch.name for ch in search(state, want_counts=False, want_facets=False).rows)

    def test_a_held_back_channel_that_is_left_out_or_stops_matching_has_left(self):
        cat_id = self.make()
        dc.set_bar(cat_id, True, None, None)
        self.check('Cinema')
        self.check('Action')
        cc.refresh([dc.owner_of_category(cat_id)])
        self.assertEqual(self.history_counts(cat_id), ['2 no longer held back'])
        cc.set_left_out(self.member(cat_id, 'Cinema').id, True)
        self.assertEqual(self.history_counts(cat_id), ['1 left'])
        db.session.get(Channel, self.ids['Action']).category_name = 'Elsewhere'
        db.session.commit()
        cc.refresh([dc.owner_of_category(cat_id)])
        self.assertEqual(self.history_counts(cat_id), ['1 left'])

    def test_a_channel_comes_back_on_the_next_check_it_passes(self):
        cat_id = self.make()
        self.check('Action', TEST_STATUS_FAILED, ago_minutes=60)
        dc.set_bar(cat_id, True, None, None)
        self.assertEqual(self.states(cat_id)['Action'], DYNAMIC_UNDER_BAR)
        self.check('Action', ago_minutes=1)
        out = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_CHECK)[dc.owner_of_category(cat_id)]
        self.assertEqual((out.joined, out.left, out.unheld), (0, 0, 1))
        self.assertEqual(self.states(cat_id)['Action'], DYNAMIC_IN)
        self.assertIn('Action', self.names())
        self.assertEqual(self.lines(cat_id)[-1].trigger, DYNAMIC_TRIGGER_CHECK)

    def test_a_cancelled_or_running_probe_is_not_a_check_and_empties_nothing(self):
        cat_id = self.make()
        for name in ('Cinema', 'Action', 'Drama'):
            self.check(name, ago_minutes=120)
        dc.set_bar(cat_id, True, None, None)
        self.assertEqual(set(self.states(cat_id).values()), {DYNAMIC_IN})
        # A run that could measure nothing: every probe cancelled, and one still going.
        self.check('Cinema', TEST_STATUS_CANCELLED, ago_minutes=5)
        self.check('Action', TEST_STATUS_CANCELLED, ago_minutes=5)
        ch = db.session.get(Channel, self.ids['Drama'])
        make_channel_test(ch, status=TEST_STATUS_FAILED, test_ended_at=None)
        db.session.commit()
        out = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_CHECK)[dc.owner_of_category(cat_id)]
        self.assertFalse(out.changed)
        self.assertEqual(set(self.states(cat_id).values()), {DYNAMIC_IN})
        self.assertEqual(sorted(self.names()), ['Action', 'Cinema', 'Drama', 'News'])

    def test_a_new_match_that_is_not_in_is_a_waiting_or_under_row_never_a_joined_one(self):
        cat_id = self.make()
        dc.set_bar(cat_id, True, None, None)
        before = len(self.lines(cat_id))
        new = make_channel(self.acct(), name='Western', category_name='Movies')
        failed = make_channel(self.acct(), name='Noir', category_name='Movies')
        db.session.commit()
        self.ids['Western'], self.ids['Noir'] = new.id, failed.id
        self.check('Noir', TEST_STATUS_FAILED)
        out = cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)[dc.owner_of_category(cat_id)]
        self.assertEqual((out.joined, out.waiting, out.under_bar), (0, 1, 1))
        lines = self.lines(cat_id)
        self.assertEqual(len(lines), before + 1)
        self.assertEqual(lines[-1].new_waiting, 1)
        self.assertEqual([(k, n) for k, n, _r in self.rows_of(lines[-1])],
                         [(DYNAMIC_CHANGE_UNDER, 'Noir'), (DYNAMIC_CHANGE_WAITING, 'Western')])
        self.assertFalse(self.member(cat_id, 'Western').sent)
        self.assertNotIn('Western', self.names())

    def test_the_score_part_reads_the_score_with_the_owners_adjustment(self):
        cat_id = self.make()
        for name in ('Cinema', 'Action'):
            self.check(name)
        self.score('Cinema', 55)
        self.score('Action', 55)
        db.session.get(Channel, self.ids['Action']).manual_health_adjustment = 10
        db.session.commit()
        dc.set_bar(cat_id, False, 60, None)
        states = self.states(cat_id)
        self.assertEqual((states['Cinema'], states['Action']), (DYNAMIC_UNDER_BAR, DYNAMIC_IN))
        self.assertEqual(self.member(cat_id, 'Cinema').reason, 'Score 55, the bar is 60')

    def test_a_reason_that_changes_inside_one_state_writes_no_history(self):
        cat_id = self.make()
        self.check('Cinema')
        self.score('Cinema', 41)
        dc.set_bar(cat_id, False, 60, None)
        before = len(self.lines(cat_id))
        since = self.member(cat_id, 'Cinema').state_since
        self.score('Cinema', 39)
        out = cc.refresh([dc.owner_of_category(cat_id)])[dc.owner_of_category(cat_id)]
        self.assertFalse(out.changed)
        member = self.member(cat_id, 'Cinema')
        self.assertEqual((member.reason, member.state_since), ('Score 39, the bar is 60', since))
        self.assertEqual(len(self.lines(cat_id)), before)

    def test_taking_the_bar_away_puts_every_match_back(self):
        cat_id = self.make()
        dc.set_bar(cat_id, True, 80, 1080)
        self.assertEqual(set(self.states(cat_id).values()), {DYNAMIC_WAITING})
        done = dc.set_bar(cat_id, False, None, None)
        self.assertEqual((done['refresh']['joined'], done['refresh']['unheld']), (0, 3))
        self.assertEqual(set(self.states(cat_id).values()), {DYNAMIC_IN})

    def test_a_left_out_channel_is_judged_and_stays_unsent(self):
        cat_id = self.make()
        cc.set_left_out(self.member(cat_id, 'Cinema').id, True)
        self.check('Cinema')
        dc.set_bar(cat_id, True, None, None)
        member = self.member(cat_id, 'Cinema')
        self.assertEqual((member.state, member.sent), (DYNAMIC_IN, False))
        self.assertNotIn('Cinema', self.names())

    def test_a_tune_in_to_a_channel_under_the_bar_names_the_reason(self):
        cat_id = self.make()
        self.check('Cinema')
        self.score('Cinema', 20)
        dc.set_bar(cat_id, False, 60, None)
        member = self.member(cat_id, 'Cinema')
        why = dc.why_not_sent(member.id, datetime.utcnow() + timedelta(minutes=1))
        self.assertIn('score 20, the bar is 60', why)
        # A player that has not fetched its list since still plays it: a leave never cuts a play.
        self.assertEqual(dc.why_not_sent(member.id, member.state_since - timedelta(minutes=1)), '')

    def test_a_search_on_whether_a_channel_is_health_checked_is_refused(self):
        for params in ('f.cat=Movies&f.other=monitored', 'f.cat=Movies&x.other=monitored'):
            with self.assertRaises(output_arrangement.Refused, msg=params) as refused:
                dc.make('Films', params)
            self.assertIn('own health check', refused.exception.message)

    def test_set_bar_refuses_what_a_bar_cannot_be(self):
        cat_id = self.make()
        for args in ((True, 101, None), (True, -1, None), (True, None, 480), (True, True, None)):
            with self.assertRaises(output_arrangement.Refused, msg=args):
                dc.set_bar(cat_id, *args)
        self.assertFalse(dc.bar_of(OutputDynamicCategory.query.filter_by(category_id=cat_id).one()).set)


class CheckJobTests(_BarCase):
    def job(self, cat_id):
        db.session.remove()
        return OnDemandTestJob.query.filter_by(collection_id=coll_of(cat_id)).one()

    def test_a_category_is_made_with_a_daily_check_in_the_maintenance_window(self):
        cat_id = self.make('Films')
        job = self.job(cat_id)
        self.assertEqual((job.name, job.group_id, job.status), ('Films - health check', None, OD_JOB_STATUS_SCHEDULED))
        self.assertTrue(job.recurring and job.recur_use_window and not job.recur_paused)
        self.assertEqual((job.recur_day, job.status_before_schedule), (0, OD_JOB_STATUS_QUEUED))
        self.assertGreater(job.scheduled_start_time, datetime.utcnow())
        self.assertEqual(check_owner.kind(job), check_owner.OWNER_COLLECTION)
        self.assertEqual(check_owner.owner_name(job), 'Films')

    def test_its_page_path_is_the_collections_page(self):
        cat_id = self.make()
        job = self.job(cat_id)
        with self.t.app.test_request_context():
            from flask import url_for
            self.assertEqual(check_owner.page(job),
                             url_for('channel_collections.collection_page', collection_id=coll_of(cat_id)))
            group_job = make_test_job('Grp', channels=[db.session.get(Channel, self.ids['News'])])
            db.session.commit()
            self.assertEqual(check_owner.page(group_job),
                             url_for('channel_groups.group_detail', group_id=group_job.group_id))
        self.assertEqual(self.client.get(f'/channels/health-checks/{job.id}').headers['Location'],
                         f'/channel-collections/{coll_of(cat_id)}')

    def test_the_check_is_named_for_the_collection_and_a_category_name_of_its_own_leaves_it(self):
        """dev/changelog/2262: the check is the collection's. A name the category is given for
        itself is not the collection's name; a rename of the collection renames both."""
        cat_id = self.make('Films')
        output_arrangement.rename_category(cat_id, 'Movies at night')
        self.assertEqual(self.job(cat_id).name, 'Films - health check')
        dc.set_name_follows(cat_id)
        cc.rename_collection(coll_of(cat_id), 'Cinema club')
        db.session.remove()
        self.assertEqual(self.job(cat_id).name, 'Cinema club - health check')
        self.assertEqual(db.session.get(OutputCategory, cat_id).name, 'Cinema club')

    def test_deleting_the_category_keeps_the_collections_check_and_its_tests_even_mid_run(self):
        """dev/changelog/2262: taking a collection off the output deletes nothing of the
        collection's, so a check that is running is no reason to refuse it."""
        cat_id = self.make()
        job = self.job(cat_id)
        job_id = job.id
        ch = db.session.get(Channel, self.ids['Cinema'])
        make_channel_test(ch, status=TEST_STATUS_COMPLETED, job_id=job_id)
        job.status = OD_JOB_STATUS_RUNNING
        db.session.commit()
        output_arrangement.delete_category(cat_id)
        db.session.remove()
        self.assertEqual(db.session.get(OnDemandTestJob, job_id).status, OD_JOB_STATUS_RUNNING)
        self.assertEqual(ChannelTest.query.filter_by(job_id=job_id).count(), 1)

    def test_a_running_check_refuses_deleting_the_collection_and_the_category_stays(self):
        cat_id = self.make()
        job = self.job(cat_id)
        job.status = OD_JOB_STATUS_RUNNING
        db.session.commit()
        with self.assertRaises(output_arrangement.Refused) as refused:
            cc.delete_collection(coll_of(cat_id), off_output=True)
        self.assertEqual(refused.exception.status, 409)
        self.assertIn('health check is running', refused.exception.message)
        db.session.remove()
        self.assertIsNotNone(db.session.get(OutputCategory, cat_id))
        self.assertEqual(sorted(self.names()), ['Action', 'Cinema', 'Drama', 'News'])
        db.session.rollback()
        db.session.remove()
        self.assertEqual(OutputDynamicMember.query.filter_by(collection_id=coll_of(cat_id)).count(), 3)
        self.assertIsNotNone(dc.check_job(cat_id))

    def test_targets_are_never_checked_first_then_oldest_and_skip_what_cannot_be_checked(self):
        cat_id = self.make()
        self.check('Cinema', ago_minutes=10)
        self.check('Action', ago_minutes=300)
        job = self.job(cat_id)
        self.assertEqual([c.name for c in check_owner.run_channels(job)], ['Drama', 'Action', 'Cinema'])
        # A cancelled probe is not a check: Cinema keeps its place by the one that measured.
        self.check('Cinema', TEST_STATUS_CANCELLED, ago_minutes=1)
        self.assertEqual([c.name for c in check_owner.run_channels(job)], ['Drama', 'Action', 'Cinema'])
        # Left out by the owner: not a target. Checks switched off: listed, and skipped.
        cc.set_left_out(self.member(cat_id, 'Action').id, True)
        db.session.get(Channel, self.ids['Drama']).test_enabled = False
        db.session.commit()
        job = self.job(cat_id)
        listed, skipped = check_owner.target_lists(job)
        self.assertEqual([c.name for c in listed], ['Drama', 'Cinema'])
        self.assertEqual(skipped, {self.ids['Drama']})
        self.assertEqual([c.name for c in check_owner.run_channels(job)], ['Cinema'])
        self.assertEqual(check_owner.run_count(job), 1)
        self.assertEqual(check_owner.run_ids(job), [self.ids['Cinema']])

    def test_a_channel_under_the_bar_is_still_a_target_and_one_that_stopped_matching_is_not(self):
        cat_id = self.make()
        self.check('Cinema', TEST_STATUS_FAILED)
        dc.set_bar(cat_id, True, None, None)
        db.session.get(Channel, self.ids['Drama']).category_name = 'Series'
        db.session.commit()
        cc.refresh([dc.owner_of_category(cat_id)], DYNAMIC_TRIGGER_SYNC)
        names = sorted(c.name for c in check_owner.run_channels(self.job(cat_id)))
        self.assertEqual(names, ['Action', 'Cinema'])

    def test_the_tester_runs_the_categorys_channels(self):
        from app import channel_tester
        cat_id = self.make()
        job_id = self.job(cat_id).id
        ran = []
        with mock.patch.object(channel_tester, '_run_channel_loop',
                               side_effect=lambda app, streams, *a, **k: ran.extend(c.name for s in streams for c in s) or True), \
                mock.patch.object(channel_tester, 'imminent_recording_conflict', return_value=None):
            channel_tester.run_on_demand_test_job(self.t.app, job_id, force=True)
        self.assertEqual(sorted(ran), ['Action', 'Cinema', 'Drama'])
        job = self.job(cat_id)
        self.assertEqual(job.status, OD_JOB_STATUS_SCHEDULED)
        self.assertIsNotNone(job.last_full_run_at)

    def test_monitored_and_channel_page_know_the_categorys_check(self):
        from app import channel_tester
        from app.routes.channels import _health_checks_for_channel
        cat_id = self.make()
        job_id = self.job(cat_id).id
        self.assertTrue({self.ids[n] for n in ('Cinema', 'Action', 'Drama')} <= channel_tester.monitored_channel_ids())
        self.assertIn(job_id, [j.id for j in _health_checks_for_channel(db.session.get(Channel, self.ids['Cinema']))])
        self.assertNotIn(job_id, [j.id for j in _health_checks_for_channel(db.session.get(Channel, self.ids['News']))])

    def test_the_group_only_routes_refuse_a_categorys_check_in_words(self):
        cat_id = self.make()
        job = self.job(cat_id)
        job.status = OD_JOB_STATUS_QUEUED
        db.session.commit()
        res = self.client.post(f'/api/channel-tests/on-demand/{job.id}/channels/{self.ids["Cinema"]}/toggle', json={})
        self.assertEqual(res.status_code, 400)
        self.assertIn("collection's page", res.get_json()['error'])
        self.assertTrue(db.session.get(Channel, self.ids['Cinema']).test_enabled)

    def test_the_schedule_routes_work_on_a_categorys_check(self):
        cat_id = self.make()
        job_id = self.job(cat_id).id
        self.assertEqual(self.client.post(f'/api/channel-tests/on-demand/{job_id}/pause-schedule', json={}).status_code, 200)
        self.assertTrue(self.job(cat_id).recur_paused)
        self.assertEqual(self.client.post(f'/api/channel-tests/on-demand/{job_id}/unschedule', json={}).status_code, 200)
        job = self.job(cat_id)
        self.assertEqual((job.status, job.recurring), (OD_JOB_STATUS_QUEUED, False))


class WindowTests(_BarCase):
    def setUp(self):
        super().setUp()
        self.cat_id = self.make()
        self.cat_job_id = OnDemandTestJob.query.filter_by(collection_id=coll_of(self.cat_id)).one().id
        news = db.session.get(Channel, self.ids['News'])
        group_job = make_test_job('Group check', channels=[news], status=OD_JOB_STATUS_SCHEDULED,
                                  recurring=True, recur_use_window=True, recur_day=0,
                                  last_full_run_at=datetime.utcnow())
        db.session.commit()
        self.group_job_id = group_job.id

    def test_a_category_check_is_due_after_every_group_check_whatever_its_last_full_run(self):
        # The category's has never finished (NULL sorts first); the group's finished a minute ago.
        ids = [j.id for j in check_window.due_jobs(datetime.utcnow() - timedelta(hours=1))
               if not j.is_system]
        self.assertEqual(ids, [self.group_job_id, self.cat_job_id])

    def test_the_window_plan_keeps_a_category_check_out_of_every_nights_total(self):
        ct_cfg = {'test_duration_seconds': 100, 'wait_between_channels_seconds': 0}
        plan = check_window.window_plan(ct_cfg)
        in_days = {c['id'] for d in plan['days'].values() for c in d['checks']}
        self.assertIn(self.group_job_id, in_days)
        self.assertNotIn(self.cat_job_id, in_days)
        self.assertEqual([(c['id'], c['seconds'], c['recur_day']) for c in plan['categories']],
                         [(self.cat_job_id, 300, 0)])

    def test_the_close_does_not_alert_for_a_category_check_left_over(self):
        from app.database import Alert
        group_job = db.session.get(OnDemandTestJob, self.group_job_id)
        group_job.completed_at = datetime.utcnow()
        db.session.commit()
        now = datetime.utcnow()
        with mock.patch.object(check_window, '_occurrence_bounds_for_closing',
                               return_value=(now - timedelta(hours=4), now)), \
                self.assertLogs('app.check_window', level='INFO') as logs:
            check_window.window_close(self.t.app)
        self.assertEqual(Alert.query.filter_by(alert_type='HEALTH_CHECK_WINDOW').count(), 0)
        self.assertTrue(any('due again in the next window' in line for line in logs.output))


class CheckEndedTests(_BarCase):
    def test_a_check_ending_queues_a_refresh_only_when_a_category_has_a_bar(self):
        cat_id = self.make()
        with mock.patch('app.scheduler.queue_output_categories_refresh', return_value=True) as queue:
            self.assertFalse(dc.check_ended())
            queue.assert_not_called()
            dc.set_bar(cat_id, True, None, None)
            queue.reset_mock()
            self.assertTrue(dc.check_ended())
            queue.assert_called_once_with(DYNAMIC_TRIGGER_CHECK, '')

    def test_the_testers_teardown_asks(self):
        from app import channel_tester
        with mock.patch('app.scheduler.note_check_ended') as note:
            channel_tester._end_run()
        note.assert_called_once_with()


class PageTests(_BarCase):
    def page(self, cat_id):
        return self.client.get(f'/iptv-output/arrange/{cat_id}').get_data(as_text=True)

    def boot(self, cat_id):
        import json
        import re
        html = self.page(cat_id)
        return json.loads(re.search(r'<script type="application/json" id="ct-boot">(.*?)</script>', html, re.S).group(1))

    def test_the_page_shows_the_bar_the_check_and_what_each_channel_misses(self):
        cat_id = self.make()
        self.check('Cinema', resolution='1280x720', fps=59.94)
        self.check('Action', TEST_STATUS_FAILED)
        self.score('Cinema', 41)
        self.score('Action', 90)
        res = self.client.post(f'/api/iptv-output/arrange/categories/{cat_id}/bar',
                               json={'alive': True, 'min_score': 60, 'min_height': 1080})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        html = self.page(cat_id)
        for text in ('The bar', 'At least 60', '1080p or higher', 'Health check', "The collection's: Every day in the "
                     'maintenance window', '2 are under the bar', '1 is waiting'):
            self.assertIn(text, html)
        # The check is run and scheduled on the collection's page (dev/changelog/2262).
        for text in ('Edit schedule', 'Check now'):
            self.assertNotIn(text, html)
        items = {it['name']: it for it in self.boot(cat_id)['items']}
        self.assertEqual(items['Cinema']['status'], 'under')
        self.assertEqual(items['Cinema']['miss'], {'score': 'Score 41, the bar is 60', 'picture': '720p, the bar is 1080p'})
        self.assertEqual((items['Cinema']['format'], items['Cinema']['checked_ok']), ('720p60', True))
        self.assertEqual(list(items['Action']['miss']), ['alive'])
        self.assertEqual((items['Drama']['status'], items['Drama']['checked'], items['Drama']['miss']), ('waiting', '', {}))

    def test_a_category_with_no_bar_says_so_and_still_has_its_check(self):
        cat_id = self.make()
        html = self.page(cat_id)
        self.assertIn('No bar: every channel of the collection is sent, working or not', html)
        self.assertIn('3 channels', html)
        self.assertNotIn('check', self.boot(cat_id))
        self.assertIsNotNone(dc.check_job(cat_id))

    def test_a_category_of_your_own_has_a_bar_and_no_check(self):
        made = output_arrangement.make_category('Mine')
        html = self.page(made['id'])
        self.assertIn('id="ct-barcard"', html)
        self.assertNotIn('id="ct-check"', html)

    def test_the_bar_route_is_everyones_and_validates(self):
        cat_id = self.make()
        url = f'/api/iptv-output/arrange/categories/{cat_id}/bar'
        self.assertEqual(self.client.post(url, json={'alive': True, 'login': self.login_id}).status_code, 409)
        self.assertEqual(self.client.post(url, json={'min_score': 5}).status_code, 400)
        self.assertEqual(self.client.post(url, json={'alive': True, 'min_score': '60'}).status_code, 400)
        self.assertEqual(self.client.post(url, json={'alive': True, 'min_height': 500}).status_code, 400)
        plain = OutputCategory.query.filter_by(origin='arrived').first().id
        self.assertEqual(self.client.post(f'/api/iptv-output/arrange/categories/{plain}/bar',
                                          json={'alive': True}).status_code, 400)

    def test_the_estimate_says_how_many_nights_a_full_pass_takes(self):
        from app.output_arrangement_view import _check_estimate
        cat_id = self.make()
        job = dc.check_job(cat_id)
        # Three channels at 3,000 s each in a four-hour window with nothing else in it: one night.
        ct = {'test_duration_seconds': 3000, 'wait_between_channels_seconds': 0,
              'window': {'start': '02:00', 'end': '06:00'}}
        est = _check_estimate(job, ct, 3)
        self.assertEqual((est['seconds'], est['window']['nights'], est['window']['others']), (9000, 1, ''))
        news = db.session.get(Channel, self.ids['News'])
        make_test_job('Group check', channels=[news], status=OD_JOB_STATUS_SCHEDULED, recurring=True,
                      recur_use_window=True, recur_day=0)
        db.session.commit()
        # The group's 3,000 s leaves 11,400 of 14,400: still one night. At 6,000 s a channel the
        # group takes 6,000, 8,400 is left, and the category's 18,000 takes three.
        self.assertEqual(_check_estimate(job, ct, 3)['window']['nights'], 1)
        ct['test_duration_seconds'] = 6000
        self.assertEqual(_check_estimate(job, ct, 3)['window']['nights'], 3)
        # A check with a time of its own is not the window's: no window part.
        job.recur_use_window = False
        self.assertIsNone(_check_estimate(job, ct, 3)['window'])


class MigrationTests(unittest.TestCase):
    def test_migration_168_adds_the_column_and_gives_each_dynamic_category_a_check_once(self):
        from app.migrations import _m168_dynamic_category_checks
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, 'm.db'))
            cur = conn.cursor()
            cur.executescript("""
                CREATE TABLE output_categories (id INTEGER PRIMARY KEY, name VARCHAR, source_name VARCHAR);
                CREATE TABLE output_dynamic_categories (id INTEGER PRIMARY KEY, category_id INTEGER);
                CREATE TABLE on_demand_test_jobs (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
                    is_system BOOLEAN NOT NULL DEFAULT 0, status VARCHAR NOT NULL, created_at DATETIME,
                    recurring BOOLEAN NOT NULL DEFAULT 0, recur_paused BOOLEAN NOT NULL DEFAULT 0,
                    recur_use_window BOOLEAN NOT NULL DEFAULT 0, group_id INTEGER);
                INSERT INTO output_categories VALUES (1, 'Films', NULL), (2, 'Arrived', NULL), (3, NULL, 'Kids');
                INSERT INTO output_dynamic_categories VALUES (1, 1), (2, 3);
                INSERT INTO on_demand_test_jobs (name, status, group_id) VALUES ('A group', 'QUEUED', 7);
            """)
            _m168_dynamic_category_checks(conn, cur)
            _m168_dynamic_category_checks(conn, cur)
            rows = cur.execute('SELECT name, status, recurring, output_category_id, group_id FROM '
                               'on_demand_test_jobs ORDER BY id').fetchall()
            self.assertEqual(rows, [('A group', 'QUEUED', 0, None, 7),
                                    ('Films - health check', 'QUEUED', 0, 1, None),
                                    ('Kids - health check', 'QUEUED', 0, 3, None)])
            index = cur.execute("SELECT sql FROM sqlite_master WHERE name = "
                                "'uq_on_demand_test_jobs_output_category'").fetchone()[0]
            self.assertIn('UNIQUE', index)
            conn.close()

    def test_an_interrupted_backfill_is_run_again_and_says_so(self):
        from app.migrations import (_BF_DYNAMIC_CATEGORY_CHECKS, _m168_dynamic_category_checks,
                                    _register_backfill)
        with tempfile.TemporaryDirectory() as tmp:
            conn = sqlite3.connect(os.path.join(tmp, 'm.db'))
            cur = conn.cursor()
            cur.executescript("""
                CREATE TABLE output_categories (id INTEGER PRIMARY KEY, name VARCHAR, source_name VARCHAR);
                CREATE TABLE output_dynamic_categories (id INTEGER PRIMARY KEY, category_id INTEGER);
                CREATE TABLE on_demand_test_jobs (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
                    is_system BOOLEAN NOT NULL DEFAULT 0, status VARCHAR NOT NULL, created_at DATETIME,
                    recurring BOOLEAN NOT NULL DEFAULT 0, recur_paused BOOLEAN NOT NULL DEFAULT 0,
                    recur_use_window BOOLEAN NOT NULL DEFAULT 0, group_id INTEGER,
                    output_category_id INTEGER);
                INSERT INTO output_categories VALUES (1, 'Films', NULL);
                INSERT INTO output_dynamic_categories VALUES (1, 1);
            """)
            # The crash state: the obligation and the column, and no job yet.
            _register_backfill(conn, cur, _BF_DYNAMIC_CATEGORY_CHECKS)
            with self.assertLogs('app.migrations', level='WARNING') as logs:
                _m168_dynamic_category_checks(conn, cur)
            self.assertTrue(any('did not' in line and 'finish' in line for line in logs.output))
            self.assertEqual(cur.execute('SELECT COUNT(*) FROM on_demand_test_jobs WHERE output_category_id = 1')
                             .fetchone()[0], 1)
            conn.close()


if __name__ == '__main__':
    unittest.main()
