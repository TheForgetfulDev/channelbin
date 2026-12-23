"""The Health checks page (app/health_checks_view.py, templates/channels/health_checks.html,
static/js/health-checks.js) against the UI standard and what it is for: every check in the app on
one list, opening its owner, counting each channel's latest result whichever check ran it, with
nothing made there (mockup 111, dev/docs/DESIGN-collections.md 9, D7, D15, dev/changelog/2263).
Throwaway temp SQLite DB - never the live dvr.db. One dev/docs/BUGS.md entry: a recording of a
replay kept its game from being checked before it started (dev/changelog/2263).

  python3 -m unittest tests.test_health_checks_page_conformance
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import seed  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402

from app import (channel_collections as cc, check_line, check_owner, db, game_check, health_checks_view as view,  # noqa: E402
                 nav, sports_match)
from app.config import load_config  # noqa: E402
from app.database import (ChannelGroup, OnDemandTestJob, OutputCategory, OutputDynamicMember,  # noqa: E402
                          RecordingSports, SportsEvent, SportsFollow, SportsLeague, UserPref)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'health_checks_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')
URL = '/channels/health-checks'


class _Case(unittest.TestCase):
    config = {}

    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        if self.config:
            self.t.sandbox_config(self.config)
        self.now = datetime.utcnow().replace(microsecond=0)
        self.account = seed.make_account('Acct')

    def channels(self, *names):
        made = [seed.make_channel(self.account, name=n) for n in names]
        db.session.commit()
        return made

    def result(self, channel, status, hours_ago=1, **kw):
        at = self.now - timedelta(hours=hours_ago)
        seed.make_channel_test(channel, status=status, test_started_at=at, test_ended_at=at, **kw)
        db.session.commit()

    def rows(self):
        db.session.commit()
        with self.t.app.test_request_context(URL):
            ctx = view.page_context(load_config())
        self.stats = ctx['stats']
        return {r.name: r for s in ctx['sections'] for r in s['rows']}

    def page(self):
        db.session.commit()
        res = self.t.client.get(URL)
        self.assertEqual(res.status_code, 200)
        return res.get_data(as_text=True)


class StoredCheckTests(_Case):
    def test_every_kind_of_check_is_listed_with_its_owners_page(self):
        one, two = self.channels('One', 'Two')
        group = seed.make_group('NBC', [one])
        coll = cc.make_collection('Films', None, [two.id])
        rows = self.rows()
        self.assertEqual({(r.kind, r.name, r.url) for r in rows.values()}, {
            (view.KIND_GUIDE, 'TV Guide', check_owner.GUIDE_PAGE),
            (view.KIND_GROUP, 'NBC', f'/channel-groups/{group.id}'),
            (view.KIND_COLLECTION, 'Films', f'/channel-collections/{coll["id"]}')})

    def test_every_owner_kind_has_a_section(self):
        kinds = {v for k, v in vars(check_owner).items() if k.startswith('OWNER_')}
        self.assertEqual(set(view._KIND_OF_OWNER), kinds)
        self.assertLessEqual(set(view._KIND_OF_OWNER.values()), {k for k, *_ in view.KINDS})

    def test_edit_schedule_is_offered_where_the_owner_has_a_place_for_it(self):
        one, = self.channels('One')
        group = seed.make_group('NBC', [one])
        cat = OutputCategory(origin='made', name='A category')
        db.session.add(cat)
        db.session.flush()
        db.session.add(OnDemandTestJob(name='cat - health check', output_category_id=cat.id))
        rows = self.rows()
        self.assertEqual(rows['NBC'].edit_url, f'/channel-groups/{group.id}?tab=settings')
        self.assertIsNone(rows['A category'].edit_url)

    def test_a_result_counts_whichever_check_ran_it(self):
        """Results are the channel's, not the check's (dev/changelog/2263)."""
        one, two, three = self.channels('One', 'Two', 'Three')
        nbc = seed.make_group('NBC', [one, two, three])
        other = seed.make_group('Other', [one])
        self.result(one, 'COMPLETED', 5, job_id=nbc.check.id)
        self.result(one, 'FAILED', 1, job_id=other.check.id)
        self.result(two, 'COMPLETED', 2)
        row = self.rows()['NBC']
        self.assertEqual((row.n, row.works, row.failed, row.unchecked), (3, 1, 1, 1))
        self.assertEqual(row.result, view.RESULT_FAILED)

    def test_a_cancelled_check_is_not_a_result(self):
        one, = self.channels('One')
        seed.make_group('NBC', [one])
        self.result(one, 'CANCELLED')
        self.assertEqual(self.rows()['NBC'].result, view.RESULT_NONE)

    def test_a_channel_its_check_skips_is_not_counted(self):
        one, two = self.channels('One', 'Two')
        seed.make_group('NBC', [one, two], test_disabled=[two.id])
        coll = cc.make_collection('Films', None, [one.id, two.id])
        member = OutputDynamicMember.query.filter_by(collection_id=coll['id'], channel_id=two.id).one()
        cc.set_check_off(member.id, True)
        self.result(two, 'FAILED')
        rows = self.rows()
        self.assertEqual([(rows[n].n, rows[n].failed) for n in ('NBC', 'Films')], [(1, 0), (1, 0)])

    def test_two_accounts_rows_of_one_stream_count_once(self):
        one, two = self.channels('One', 'One again')
        seed.make_group('NBC', [one])
        seed.one_stream(one, two)
        self.result(one, 'COMPLETED')
        row = self.rows()['NBC']
        self.assertEqual((row.n, row.works), (1, 1))

    def test_each_schedule_in_its_own_words(self):
        one, = self.channels('One')
        soon = self.now + timedelta(days=1)
        cases = {
            'Recurs': (dict(status='SCHEDULED', recurring=True, recur_day=0, recur_hour=2, recur_minute=0,
                            scheduled_start_time=soon), view.SCHED_RECUR, 'Next '),
            'Once': (dict(status='SCHEDULED', scheduled_start_time=soon), view.SCHED_ONCE, 'Once, '),
            'Paused': (dict(status='SCHEDULED', recurring=True, recur_paused=True, recur_day=0, recur_hour=2,
                            recur_minute=0), view.SCHED_PAUSED, 'Paused'),
            'Done': (dict(status='COMPLETED', completed_at=self.now), view.SCHED_NONE, 'No schedule'),
            'Stopped': (dict(status='CANCELLED'), view.SCHED_NONE, 'Cancelled'),
            'Running': (dict(status='RUNNING', recurring=True, recur_day=0, recur_hour=2, recur_minute=0),
                        view.SCHED_RECUR, 'Running'),
        }
        for name, (fields, _sched, _words) in cases.items():
            seed.set_check(seed.make_group(name, [one]), **fields)
        rows = self.rows()
        for name, (_fields, sched, words) in cases.items():
            with self.subTest(name):
                self.assertEqual(rows[name].sched, sched)
                self.assertTrue(rows[name].when.startswith(words), rows[name].when)
        self.assertEqual(rows['Running'].now, view.NOW_RUNNING)
        self.assertTrue(rows['Once'].once_at)
        self.assertFalse(rows['Recurs'].once_at)

    def test_a_check_in_line_says_it_waits(self):
        group = seed.make_group('NBC', self.channels('One'))
        db.session.commit()
        with mock.patch.object(check_line, '_kick'):
            check_line.add_job(group.check.id)
        row = self.rows()['NBC']
        self.assertEqual((row.now, row.when), (view.NOW_WAITING, 'Waiting in line'))

    def test_the_batched_readers_answer_as_the_single_ones_do(self):
        one, two, three = self.channels('One', 'Two', 'Three')
        inner = seed.make_group('Inner', [three])
        for m in inner.memberships:
            m.recording_enabled = True  # participation-write-ok: a fixture
        seed.make_group('NBC', [one, two], test_disabled=[two.id])
        coll = cc.make_collection('Films', None, [one.id, two.id])
        cc.add_group(cc.of_collection(coll['id']), inner.id)
        cc.make_collection('Empty')
        cat = OutputCategory(origin='made', name='A category')
        db.session.add(cat)
        db.session.flush()
        db.session.add(OnDemandTestJob(name='cat - health check', output_category_id=cat.id))
        db.session.commit()
        jobs = OnDemandTestJob.query.all()
        ids, names = check_owner.run_ids_by_job(jobs), check_owner.names_by_job(jobs)
        self.assertEqual(len(jobs), 6)
        self.assertTrue(any(three.id in ids[j.id] for j in jobs if j.collection_id))
        for job in jobs:
            with self.subTest(job.name):
                self.assertEqual(sorted(ids[job.id]), sorted(check_owner.run_ids(job)))
                self.assertEqual(names[job.id], check_owner.owner_name(job))


class GameTests(_Case):
    config = {'channel_testing': {'game_check': {'enabled': True, 'lead_minutes': 120}}}

    def setUp(self):
        super().setUp()
        self.league = SportsLeague(tsdb_id=4391, name='NFL', sport='Pretend Ball', current_season='2026')
        db.session.add(self.league)
        db.session.flush()
        self.answer(check_games='all')

    def answer(self, **answers):
        self.t.sandbox_config({**self.config, 'sports_data': {'game_times': {'leagues': {'4391': answers}}}})

    def follow(self):
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))

    def game(self, name, start, **kw):
        event = SportsEvent(tsdb_id=SportsEvent.query.count() + 1, league_id=self.league.id, name=name,
                            season='2026', round=1, start_at=start, guide_start=start, local_date=start.date(), **kw)
        db.session.add(event)
        db.session.flush()
        return event

    def games(self):
        return {n: r for n, r in self.rows().items() if r.kind == view.KIND_GAME}

    def test_a_game_that_will_be_checked_shows_when(self):
        self.follow()
        start = self.now + timedelta(hours=10)
        self.game('Soon', start)
        self.game('Next week', self.now + timedelta(days=6))
        rows = self.games()
        self.assertEqual(list(rows), ['Soon'])
        self.assertEqual((rows['Soon'].sched, rows['Soon'].next_at), (view.SCHED_AUTO, start - timedelta(hours=2)))

    def test_a_game_nothing_will_check_is_not_listed(self):
        self.game('Not followed', self.now + timedelta(hours=10))
        self.assertEqual(self.games(), {})
        self.follow()
        self.answer(check_games='off')
        self.assertEqual(self.games(), {})

    def record(self, event, start, airing='first'):
        rec = seed.make_recording(status='SCHEDULED', start_time=start, stop_time=start + timedelta(hours=3))
        db.session.add(RecordingSports(recording_id=rec.id, tsdb_event_id=event.tsdb_id, league_name='NFL',
                                       event_name=event.name, strength='strong', airing=airing, reason='x',
                                       linked_at=self.now, updated_at=self.now))
        db.session.commit()
        return rec

    def test_a_recorded_game_is_listed_though_nobody_follows_it(self):
        self.answer(check_games='recorded')
        event = self.game('Recorded', self.now + timedelta(hours=10))
        self.record(event, event.start_at - timedelta(minutes=30))
        row = self.games()['Recorded']
        self.assertIn('before your recording of it starts', row.tip)
        self.assertEqual(row.next_at, event.start_at - timedelta(minutes=150))

    def test_a_recording_of_a_replay_leaves_the_game_to_the_check_before_it(self):
        """dev/docs/BUGS.md, dev/changelog/2263: the recording's own check skips a replay."""
        self.follow()
        start = self.now + timedelta(hours=1)
        event = self.game('Tonight', start)
        rec = self.record(event, start + timedelta(days=1), airing='replay')
        cfg = load_config()
        self.assertIsNone(sports_match.recording_live_game(rec))
        self.assertEqual([e.name for e in game_check.due_events(cfg, self.now)], ['Tonight'])
        self.assertEqual(self.games()['Tonight'].when, 'Due now')
        self.answer(check_games='recorded')
        self.assertEqual(self.games(), {})

    def test_the_day_ahead_is_measured_to_the_check(self):
        self.follow()
        self.game('In reach', self.now + timedelta(hours=25))
        self.game('Too far', self.now + timedelta(hours=27))
        self.assertEqual(list(self.games()), ['In reach'])

    def test_how_the_last_check_ended_is_said(self):
        at = self.now - timedelta(hours=5)
        records = {
            'Done': ({'ran': True}, 'Ran '),
            'Stopped': ({'ran': True, 'stop': game_check.STOP_STOPPED}, 'Stopped '),
            'Error': ({'ran': True, 'error': 'x'}, 'Ended on an error, '),
            'Cut off': ({'running': True}, 'Cut off'),
        }
        for name, (record, _words) in records.items():
            self.game(name, self.now - timedelta(days=1), channel_check_at=at,
                      channel_check=json.dumps({'ended_at': at.isoformat(), **record}))
        self.game('Refused', self.now - timedelta(days=1), channel_check_at=self.now, channel_check=json.dumps(
            {'ran': False, 'summary': 'Every account is off.', 'ended_at': self.now.isoformat()}))
        rows = self.games()
        self.assertEqual(set(rows), set(records), 'a check that could not run is not one of the last checked')
        for name, (_record, words) in records.items():
            with self.subTest(name):
                self.assertTrue(rows[name].when.startswith(words), rows[name].when)
        self.assertNotIn('has not run yet', rows['Cut off'].tip)
        self.follow()
        self.game('Tomorrow', self.now + timedelta(hours=10), channel_check=json.dumps(
            {'ran': False, 'summary': 'Every account is off.', 'ended_at': self.now.isoformat()}))
        row = self.games()['Tomorrow']
        self.assertIn('could not run: Every account is off.', row.tip)
        self.assertEqual(row.last, '')

    def test_every_pass_state_has_words(self):
        for state in game_check.PASS_STATES.values():
            words = view._last_words({'state': state, 'ended_at': None, 'summary': ''}, view._When())
            self.assertTrue(all(words), state)

    def test_a_league_with_an_automatic_check_lists_its_games(self):
        self.follow()
        self.answer(check_games='off', auto_check={'rule': 'all'})
        self.game('Tonight', self.now + timedelta(hours=10))
        row = self.games()['Tonight']
        self.assertEqual((row.sched, row.when, row.next_at), (view.SCHED_AUTO, 'As channels are listed', None))

    def test_the_last_five_checked_whichever_way_each_was(self):
        old = self.now - timedelta(days=3)
        for i in range(6):
            self.game(f'Checked {i}', old, channel_check_at=old + timedelta(hours=i))
        # An automatic pass keeps only its own end, and a record that cannot be read has none.
        ended = (old + timedelta(hours=9)).isoformat()
        self.game('By itself', old, channel_check=json.dumps({'auto': True, 'ran': True, 'ended_at': ended}))
        self.game('Unreadable', old, channel_check='{not json')
        rows = self.games()
        self.assertEqual(set(rows), {'By itself', 'Checked 5', 'Checked 4', 'Checked 3', 'Checked 2'})
        self.assertEqual({r.sched for r in rows.values()}, {view.SCHED_NONE})

    def test_a_running_check_of_a_game(self):
        event = self.game('Live', self.now - timedelta(hours=1))
        db.session.commit()
        from app import channel_tester
        status = {**channel_tester.get_status(), 'is_running': True, 'run_kind': 'game_check',
                  'game_check_event_id': event.id, 'completed_channels': 3, 'total_channels': 12}
        with mock.patch.object(channel_tester, 'get_status', return_value=status):
            row = self.games()['Live']
        self.assertEqual((row.now, row.when), (view.NOW_RUNNING, 'Running, 3 of 12'))


class PageTests(_Case):
    def test_the_parts_are_the_standards(self):
        seed.make_group('NBC', self.channels('One'))
        html = self.page()
        self.assertIn('<h1>Health checks</h1>', html)
        for part in ('class="stat-row row-4"', 'class="card band-list"', 'class="band-row"', 'class="band-name"',
                     'id="hc-filter-menu"', 'id="hc-saved-menu"', 'id="hc-sort-menu"', 'data-hc-sig='):
            self.assertIn(part, html)

    def test_a_filter_with_saving_and_no_quick_chips(self):
        """The owner's call: a filter button that saves, in place of the mockup's chips."""
        db.session.add(UserPref(key=view.SAVED_FILTERS_PREF, value=json.dumps(
            [{'name': 'Broken', 'filters': [['result', 'failed']], 'is_default': True}])))
        html = self.page()
        self.assertNotIn('class="chip" data-quick', html)
        boot = json.loads(re.search(r'id="hc-boot">(.*?)</script>', html, re.S).group(1))
        self.assertEqual(boot['saved']['key'], view.SAVED_FILTERS_PREF)
        self.assertEqual(boot['saved']['list'][0]['name'], 'Broken')

    def test_nothing_is_made_here(self):
        html = self.page()
        main = html[html.index('<h1>Health checks</h1>'):]
        self.assertNotIn('btn-primary', main[:main.index('id="hc-boot"')])

    def test_a_game_offers_only_open(self):
        db.session.add(SportsLeague(id=1, tsdb_id=1, name='NFL', sport='Pretend Ball'))
        db.session.add(SportsEvent(tsdb_id=1, league_id=1, name='A game', season='2026', start_at=self.now,
                                   local_date=self.now.date(), channel_check_at=self.now))
        html = self.page()
        row = html[html.index('data-check="game-'):]
        row = row[:row.index('id="hc-none"')]
        self.assertIn('>Open</a>', row)
        self.assertNotIn('Test now', row)
        self.assertNotIn('Edit schedule', row)

    def test_it_sits_under_system_above_alerts(self):
        admin = next(g for g in nav.GROUPS if g.key == 'admin')
        system = next(f for f in admin.items if f.key == 'system')
        self.assertEqual([link.key for link in system.links][:2], ['checks', 'alerts'])
        self.assertTrue(nav.link('checks').lit('channels.channels_health_checks_guide'))
        self.assertFalse(nav.link('groups').lit('channels.channels_health_checks_guide'))

    def test_the_guide_checks_link_in_settings_opens_the_guides_check(self):
        html = self.t.client.get('/settings').get_data(as_text=True)
        self.assertRegex(html, r'href="/channels/health-checks/guide">TV Guide health check</a>')


@unittest.skipIf(shutil.which('node') is None or not os.path.isdir(JSDOM), 'node or jsdom not installed')
class ScriptTests(_Case):
    """The page's script over the page as rendered (tests/support/health_checks_page.mjs)."""

    def test_find_filter_sort_and_test(self):
        one, two, three = self.channels('One', 'Two', 'Three')
        seed.set_check(seed.make_group('NBC', [one, two], in_guide=False), status='SCHEDULED',
                       scheduled_start_time=self.now + timedelta(days=1))
        seed.make_group('Zed', [three], in_guide=False)
        cc.make_collection('Films', None, [one.id])
        self.result(one, 'FAILED')
        self.result(three, 'COMPLETED')
        nbc = ChannelGroup.query.filter_by(name='NBC').one().check.id
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as fh:
                fh.write(self.page())
            proc = subprocess.run([shutil.which('node'), HARNESS, tmp, REPO], capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
        out = json.loads(proc.stdout)
        self.assertEqual(out['errors'], [])
        # The TV Guide's check tests a channel of every group with no repeating schedule, so it counts
        # NBC's failed one.
        self.assertEqual(out['all'], ['TV Guide', 'NBC', 'Zed', 'Films'])
        self.assertEqual(out['found'], {'names': ['Films'], 'count': '1', 'sections': ['collection']})
        self.assertEqual(out['failed_tile'], {'names': ['TV Guide', 'NBC', 'Films'], 'chips': ['Last result is Some failed']})
        self.assertEqual(out['failed_tile_again'], ['TV Guide', 'NBC', 'Zed', 'Films'])
        self.assertEqual(out['scheduled_tile'], ['TV Guide', 'NBC', 'Films'])
        self.assertEqual(out['is_not'], ['TV Guide', 'Films'])
        self.assertEqual(out['nothing'], {'names': [], 'empty': True})
        self.assertEqual(out['cleared'], ['TV Guide', 'NBC', 'Zed', 'Films'])
        self.assertEqual(out['by_name_reversed'], ['TV Guide', 'Zed', 'NBC', 'Films'])
        self.assertEqual(out['by_next'], ['TV Guide', 'NBC', 'Zed', 'Films'])
        self.assertEqual(out['saved'], [{'name': 'Mine', 'filters': [['kind', 'group']], 'is_default': False}])
        # A check scheduled once asks what becomes of its schedule before it starts.
        self.assertEqual(out['asked'], 'Run the health check of NBC now')
        self.assertEqual(out['started'], [{'path': f'/api/channel-tests/on-demand/{nbc}/start',
                                           'body': {'keep_schedule': True}}])
        # A swap for a fresh render keeps the filter, and an unchanged signature swaps nothing.
        self.assertEqual(out['after_refresh'], ['NBC', 'Zed'])
        self.assertEqual(out['refreshes'], [0, 1])


if __name__ == '__main__':
    unittest.main()
