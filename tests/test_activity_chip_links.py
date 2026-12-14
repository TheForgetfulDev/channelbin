"""Tier 2 - every row the top bar's chips list names a page, and the chips themselves do not
navigate (dev/changelog/949; the lists themselves since dev/changelog/1964).

Three separate claims, and the behavioral half of each is worth asserting because each
one was previously true in the other direction:

1. `_activity_status_dict()` emits an `href` on every background task, every queued health
   check and every recording it names. A row without one renders a dead `#` link, which is
   worse than plain text - the list would look clickable and do nothing.
2. The href points at the thing the row is ABOUT, not at one shared list page. A
   conversion names its recording; a sync names its account; a running health check its
   group (design/standard.md §4.16).
3. The chips are `<button>`, not `<a>`. A tap is the only gesture a phone has, so a
   chip that navigated on tap could never be read there.

What the script does with the rows is tests/test_top_bar_js.py.
"""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app import search_index as SI  # noqa: E402
from app.database import SearchIndexState  # noqa: E402

ACTIVITY_URL = '/api/activity/status'
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(REPO, rel), encoding='utf-8') as fh:
        return fh.read()


def _past_window(**kw):
    now = datetime.utcnow()
    return seed.make_recording(start_time=now - timedelta(minutes=20),
                               stop_time=now + timedelta(minutes=40), **kw)


class TaskRowsCarryTheirOwnDestinationTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def _body(self):
        return self.t.client.get(ACTIVITY_URL).get_json()

    def test_a_converting_recording_links_to_that_recording(self):
        rec = _past_window(status='CONVERTING', name='Race day')
        db.session.commit()
        tasks = self._body()['background']['tasks']
        self.assertEqual([t['href'] for t in tasks], [f'/recordings/{rec.id}'])

    def test_two_recordings_in_a_phase_link_to_two_different_pages(self):
        """The defect this guards is one generic /jobs link on every row: with two
        tasks up, a tooltip that sends both to the same page has not answered the
        question the user clicked to ask."""
        a = _past_window(status='ANALYZING', name='First')
        b = _past_window(status='ANALYZING', name='Second')
        db.session.commit()
        hrefs = {t['href'] for t in self._body()['background']['tasks']}
        self.assertEqual(hrefs, {f'/recordings/{a.id}', f'/recordings/{b.id}'})

    def test_a_syncing_account_links_to_that_account(self):
        acc = seed.make_account(name='Provider one')
        acc.status = 'SYNCING'
        db.session.commit()
        tasks = self._body()['background']['tasks']
        self.assertEqual([t['href'] for t in tasks], [f'/accounts/{acc.id}'])

    def test_a_rebuilding_index_links_to_the_maintenance_index_card(self):
        db.session.add(SearchIndexState(name=SI.SEARCH_INDEX_PROGRAMS,
                                        status=SI.STATUS_BUILDING))
        db.session.commit()
        task = next(t for t in self._body()['background']['tasks']
                    if t['label'] == 'Search index rebuild')
        self.assertEqual(task['href'], '/maintenance#m-index')

    def test_every_background_task_carries_an_href(self):
        """The tooltip renders every row as a link, so a row with no href is a dead
        one. Asserted over a mixed set rather than per kind, so a NEW kind added to
        _activity_status_dict() without an href fails here."""
        _past_window(status='CONCATENATING', name='Joining')
        _past_window(status='CONVERTING', name='Converting')
        seed.make_account(name='Provider one').status = 'SYNCING'
        db.session.add(SearchIndexState(name=SI.SEARCH_INDEX_CHANNELS,
                                        status=SI.STATUS_BUILDING))
        db.session.commit()
        tasks = self._body()['background']['tasks']
        self.assertEqual(len(tasks), 4)
        for t in tasks:
            self.assertTrue(t.get('href'), f'background task with no href: {t}')

    def test_an_active_recording_row_links_to_its_recording(self):
        rec = _past_window(status='IN_PROGRESS', name='Live one')
        db.session.commit()
        active = self._body()['recording']['active']
        self.assertEqual([r['href'] for r in active], [f'/recordings/{rec.id}'])

    def test_the_next_scheduled_recording_row_links_to_its_recording(self):
        now = datetime.utcnow()
        rec = seed.make_recording(status='SCHEDULED',
                                  start_time=now + timedelta(hours=2),
                                  stop_time=now + timedelta(hours=3))
        db.session.commit()
        payload = self._body()['recording']
        self.assertEqual(payload['state'], 'dim')
        self.assertEqual(payload['next_scheduled']['href'], f'/recordings/{rec.id}')
        self.assertEqual([r['href'] for r in payload['scheduled']], [f'/recordings/{rec.id}'])

    def test_the_scheduled_list_stops_at_its_length_and_the_count_does_not(self):
        from app.routes.dashboard import SCHEDULED_ROWS
        now = datetime.utcnow()
        for i in range(SCHEDULED_ROWS + 2):
            seed.make_recording(status='SCHEDULED', start_time=now + timedelta(hours=2 + i),
                                stop_time=now + timedelta(hours=3 + i))
        db.session.commit()
        payload = self._body()['recording']
        self.assertEqual(len(payload['scheduled']), SCHEDULED_ROWS)
        self.assertEqual(payload['scheduled_count'], SCHEDULED_ROWS + 2)

    def test_a_recording_row_names_its_channel_and_when(self):
        ch = seed.make_channel(seed.make_account(), name='NBC Sports')
        rec = _past_window(status='IN_PROGRESS', name='Live one', channel_id=ch.id)
        db.session.commit()
        row = self._body()['recording']['active'][0]
        self.assertEqual(row['id'], rec.id)
        self.assertEqual(row['channel'], 'NBC Sports')
        self.assertTrue(row['ends_at'])
        self.assertTrue(row['ends_in'].startswith('in '))


def _group_with_check(name):
    """A group and its one health check (a group's check is made with it)."""
    from app.database import OnDemandTestJob
    group = seed.make_group(name=name)
    db.session.commit()
    job = OnDemandTestJob.query.filter_by(group_id=group.id).first()
    if job is None:
        job = OnDemandTestJob(name=f'{name} check', group_id=group.id)
        db.session.add(job)
        db.session.commit()
    return group, job


class TesterRunDestinationTests(unittest.TestCase):
    """A running health check opens what it works on, not the Jobs page
    (design/standard.md §4.16, dev/changelog/1957)."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def _href(self, **status):
        from app.routes.dashboard import _tester_run_href
        with self.t.app.test_request_context():
            return _tester_run_href(status)

    def test_a_groups_check_opens_its_group(self):
        group, job = _group_with_check('NBC')
        self.assertEqual(self._href(run_kind='job', current_job_id=job.id),
                         f'/channel-groups/{group.id}')

    def test_a_pre_recording_check_opens_its_recording(self):
        self.assertEqual(self._href(run_kind='pre_check', pre_check_recording_id=7), '/recordings/7')

    def test_a_one_off_test_opens_its_channel(self):
        self.assertEqual(self._href(run_kind='one_off', current_channel_id=12), '/channels/12')

    def test_a_check_whose_owner_is_gone_opens_the_jobs_page(self):
        self.assertEqual(self._href(run_kind='job', current_job_id=999), '/jobs')


class QueuedChecksTests(unittest.TestCase):
    """A health check waiting for the tester is listed under the running work, with its own
    destination (app/check_line.py)."""

    def setUp(self):
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_a_waiting_check_is_listed_with_its_groups_page(self):
        from app import check_line
        group, job = _group_with_check('FS1')
        check_line.add_job(job.id)
        queued = self.t.client.get(ACTIVITY_URL).get_json()['background']['queued']
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]['href'], f'/channel-groups/{group.id}')
        self.assertIn(job.name, queued[0]['label'])


class ChipsDoNotNavigateTests(unittest.TestCase):
    """Source-shape guards on the chips' markup (base.html's top_chips() macro)."""

    def setUp(self):
        self.macro = _read('templates/base.html').split('{% macro top_chips(desk) %}', 1)[1] \
                                                  .split('{% endmacro %}', 1)[0]

    def test_no_chip_is_a_link(self):
        self.assertNotIn('<a ', self.macro)
        self.assertNotIn('href', self.macro)
        self.assertEqual(self.macro.count('<button type="button" class="topchip'), 6)

    def test_every_chip_names_itself_for_a_screen_reader(self):
        """Several carry only a number; each says what it counts."""
        self.assertEqual(len(re.findall(r'aria-label="[^"]+"', self.macro)), 6)

    def test_the_five_that_open_a_list_say_which(self):
        self.assertEqual(re.findall(r'data-pop="(\w+)"', self.macro), ['stats', 'jobs', 'watch', 'rec', 'bell'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
