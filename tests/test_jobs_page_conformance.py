"""The Jobs tab against the designs that produced it.

Converted onto the generic components in dev/changelog/446, redrawn from mockup 106 in
dev/changelog/2139: one card holding the shared plain table (design/standard.md 4.11,
static/js/plain-table.js), drawn by static/js/jobs.js from the page's boot list. Each case is
a decision a careless edit would quietly undo:

  * The list is the plain table in a `.band-list` card: a search and + Filter in its list bar
    (the All and "Near another job" chips became + Filter values, one shape on every table,
    dev/changelog/2139), headings that sort, a phone card a row.
  * Overlap is a dot plus a left EDGE, never a row tint. The edge is an inset shadow rather
    than a border, because a border on a `td` moves that cell's content while its neighbours
    stay put; the dot's colors are said in words in the card's note.
  * Every job type gets an explicit entry. A type added to _build_job_list must be named in
    jobs.js rather than drawn as a real one it is not.
  * Row actions live behind a kebab, and a job with no actions renders no empty menu.

The rows are drawn in jsdom (tests/support/jobs_render.py), since the server's HTML holds
only the boot list.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_jobs_page_conformance
"""
import os
import re
import unittest
from unittest import mock

from tests.support.app import make_test_app
from tests.support import jobs_render

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

JOBS = [
    {'id': 'start_12', 'display_name': 'Record: The Bear', 'type': 'one_off',
     'next_run_et': 'Aug 03, 2026 09:00 PM', 'next_run_relative': 'in 2 hours',
     'stop_run_et': 'Aug 03, 2026 10:00 PM', 'schedule_description': None,
     'edit_url': '/recordings/12', 'cancel_url': '/api/jobs/cancel/12',
     'overlap': 'red'},
    {'id': 'sync_1', 'display_name': 'Account sync: provider-one', 'type': 'recurring',
     'next_run_et': 'Aug 04, 2026 03:00 AM', 'next_run_relative': 'in 8 hours',
     'stop_run_et': None, 'schedule_description': 'every 12 hours',
     'edit_url': '/settings?q=sync', 'run_url': '/api/accounts/1/sync',
     'skip_url': '/api/jobs/skip/sync_1', 'overlap': 'yellow'},
    {'id': 'active_9', 'display_name': 'Health check: Sports HD', 'type': 'active',
     'next_run_et': 'running', 'next_run_relative': 'now', 'stop_run_et': None,
     'schedule_description': 'running now', 'edit_url': None, 'overlap': 'green'},
    {'id': 'post_script', 'display_name': 'Post-processing script', 'type': 'on_event',
     'next_run_et': 'after each recording', 'next_run_relative': '', 'stop_run_et': None,
     'schedule_description': 'Runs after each recording finishes post-processing',
     'edit_url': '/settings?q=post_script', 'run_url': '/api/jobs/run-post-script',
     'run_keep_schedule_prompt': True, 'overlap': 'green'},
    {'id': 'check_wait_1', 'display_name': 'Health check: Waiting', 'type': 'waiting',
     'next_run_et': 'When the tester is free', 'next_run_relative': 'next in line',
     'stop_run_et': None, 'schedule_description': 'Waits for the tester',
     'edit_url': None, 'cancel_url': '/api/check-line/1/cancel', 'cancel_waiting': True,
     'overlap': 'green', 'overlap_waiting': True},
]


def _tr_rows(html):
    body = html.split('<tbody>')[1].split('</tbody>')[0]
    return re.findall(r'<tr\b.*?</tr>', body, re.S)


def _style(html):
    return re.search(r'<style>(.*?)</style>', html, re.S).group(1)


@unittest.skipIf(not jobs_render.available(), 'node or jsdom not installed')
class JobsPageConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # One app and one render for the whole class: every case reads the markup and
        # none rewrites the state it was rendered from (dev/changelog/979).
        cls.t = make_test_app()
        cls.client = cls.t.app.test_client()
        cls.patcher = mock.patch('app.routes.jobs._build_job_list', return_value=JOBS)
        cls.patcher.start()
        cls.html = cls.client.get('/jobs').get_data(as_text=True)
        cls.card = jobs_render.jobs_card(cls.html)

    @classmethod
    def tearDownClass(cls):
        cls.patcher.stop()
        cls.t.cleanup()

    def _row(self, name):
        return [r for r in _tr_rows(self.card) if name in r][0]

    def test_the_page_renders(self):
        self.assertEqual(self.client.get('/jobs').status_code, 200)

    def test_page_has_exactly_one_h1(self):
        h1s = re.findall(r'<h1[^>]*>(.*?)</h1>', self.html, re.S)
        self.assertEqual(len(h1s), 1)
        self.assertTrue(h1s[0].startswith('System '), h1s[0])
        self.assertRegex(self.html, r'<a class="tab active" href="/jobs" aria-current="page">Jobs</a>')

    def test_the_table_is_the_plain_table_in_a_band_list_card(self):
        self.assertRegex(self.card, r'^<section class="card band-list" id="jb-card">')
        self.assertIn('<div id="jb-table" class="ptable">', self.card)
        self.assertIn('<table class="tbl pcard">', self.card)
        self.assertIn('data-pt-q', self.card, 'the list bar lost its search')
        self.assertIn('data-pt-filter', self.card, 'the list bar lost + Filter')
        self.assertIn('class="btn btn-sm sort-btn"', self.card, "a phone's Sort is gone")
        self.assertEqual(len(_tr_rows(self.card)), len(JOBS))
        for gone in ('jb-legend', 'id="jb-live"', 'jobs-table', 'tbl-cards'):
            self.assertNotIn(gone, self.html + self.card, gone)

    def test_near_another_job_is_a_filter_not_a_chip(self):
        """Jobs' All and "Near another job" chips moved into + Filter (dev/changelog/2139), so
        the list bar has no toggle chip, and the script names the filter."""
        self.assertNotIn('data-pt-toggle', self.card)
        with open(os.path.join(REPO, 'static/js/jobs.js'), encoding='utf-8') as fh:
            js = fh.read()
        self.assertIn("label: 'Near another job'", js)
        self.assertIn("label: 'Type'", js)

    def test_the_headings_sort_and_next_run_is_the_start(self):
        heads = re.findall(r'<th class="([^"]*)"[^>]*>([^<]*)', self.card)
        self.assertEqual([h for _c, h in heads], ['Job name', 'Type', 'Next run', 'Schedule', ''])
        self.assertRegex(self.card, r'<th class="sortable jb-c-next sorted"[^>]*aria-sort="ascending"')

    def test_the_name_column_is_not_a_repeat_of_the_card_title(self):
        """The card is titled "Jobs"; a column also called "Job" read as a stutter."""
        self.assertIn('>Job name<', self.card)

    def test_each_cell_has_its_place_in_the_phone_card(self):
        """A phone card (design/standard.md 4.10) places each cell by its pc-* class, and the
        name cell carries every line the desktop-only Next run and Schedule columns hold."""
        row = self._row('Record: The Bear')
        self.assertIn('<td class="pc-main jb-c-name">', row)
        self.assertIn('<td class="pc-chips jb-c-type">', row)
        self.assertIn('<td class="row-menu pc-menu jb-c-menu">', row)
        self.assertIn('<div class="row-sub pc-only">Next: Aug 03, 2026 09:00 PM (in 2 hours)</div>', row)
        self.assertIn('<div class="row-sub pc-only">Stops Aug 03, 2026 10:00 PM</div>', row)
        sync = self._row('Account sync')
        self.assertIn('<div class="row-sub pc-only">every 12 hours</div>', sync)

    def test_overlap_is_an_edge_and_a_dot_not_a_row_tint(self):
        """A tinted `background` on the `tr` is the status tint the standard rules out, and
        it also fights `.tbl tbody tr:hover`."""
        style = _style(self.html)
        rules = re.findall(r'tr\.jb-(red|yellow) td:first-child[^{]*{([^}]*)}', style)
        self.assertTrue(rules)
        for key, decl in rules:
            self.assertNotIn('background', decl, key)
        painted = [(k, d) for k, d in rules if 'none' not in d]
        self.assertEqual(sorted(k for k, _ in painted), ['red', 'yellow'])
        for key, decl in painted:
            self.assertIn('inset', decl, key)
        self.assertRegex(self._row('Record: The Bear'), r'^<tr data-key="start_12" class="jb-red">')
        self.assertRegex(self._row('Account sync'), r'^<tr data-key="sync_1" class="jb-yellow">')
        self.assertRegex(self._row('Sports HD'), r'^<tr data-key="active_9">')

    def test_the_phone_card_carries_the_overlap_edge_on_the_row(self):
        """Below 960px the row IS the card, so an edge on its first cell marks one line of
        the card rather than the card (dev/changelog/1017)."""
        phone = re.search(r'@media \(max-width: 960px\) {(.*?)\n}', _style(self.html), re.S)
        self.assertIsNotNone(phone, 'the jobs page lost its phone block entirely')
        body = phone.group(1)
        for key, token in (('red', '--bad'), ('yellow', '--warn')):
            self.assertRegex(body, rf'\.pcard tbody tr\.jb-{key} {{[^}}]*inset[^}}]*{token}')
            self.assertRegex(body, rf'tr\.jb-{key} td:first-child[^{{]*{{[^}}]*box-shadow: none')

    def test_every_overlap_state_explains_itself(self):
        """CLAUDE.md principle 1 - a colored dot the user cannot decode is a number they
        cannot explain. Each dot carries its own tooltip, a job left out of the comparison
        says so, and the card's note names every color in words."""
        for row in _tr_rows(self.card):
            tip = re.search(r'<span class="jb-dot (\w+) tip-plain" data-tip="([^"]*)"', row)
            self.assertIsNotNone(tip, row[:120])
            self.assertTrue(tip.group(2).strip())
        self.assertIn('<span class="jb-dot none tip-plain" data-tip="Not compared', self._row('Health check: Waiting'))
        note = self.card[self.card.index('<p class="card-note">'):self.card.index('</p>')]
        for words in ('at the same time', 'within 5 minutes', 'nothing near', 'not compared'):
            self.assertIn(words, note)

    def test_every_job_type_has_its_own_entry(self):
        """CLAUDE.md: a branch over an enum names every state. The page once rendered
        "One-off" for anything unrecognized."""
        badges = [re.search(r'<span class="badge (b-\w+)">([^<]*)</span>', r).groups()
                  for r in _tr_rows(self.card)]
        self.assertEqual(sorted(badges), sorted([
            ('b-sched', 'One-off'), ('b-neutral', 'Recurring'), ('b-running', 'Active'),
            ('b-sched', 'Per recording'), ('b-warn', 'Waiting')]))

    def test_an_unknown_job_type_is_not_rendered_as_a_real_one(self):
        odd = dict(JOBS[0], id='mystery_1', type='not_a_real_type', display_name='Something new')
        with mock.patch('app.routes.jobs._build_job_list', return_value=[odd]):
            card = jobs_render.jobs_card(self.client.get('/jobs').get_data(as_text=True))
        badge = re.search(r'<span class="badge (b-\w+)">([^<]*)</span>', card).groups()
        self.assertEqual(badge, ('b-abort', 'not_a_real_type'))

    def test_row_actions_are_behind_a_kebab(self):
        with_actions = [r for r in _tr_rows(self.card) if 'data-menu' in r]
        self.assertEqual(len(with_actions), 4)
        for row in with_actions:
            self.assertEqual(row.count('data-menu'), 1)
            self.assertIn('<div class="menu pop-left">', row)

    def test_a_job_with_no_actions_renders_no_menu(self):
        """An empty popover is a control that does nothing when clicked."""
        row = self._row('Health check: Sports HD')
        self.assertNotIn('data-menu', row)
        self.assertIn('<td class="row-menu pc-menu jb-c-menu"></td>', row)

    def test_the_run_action_carries_what_the_prompt_needs(self):
        """The Run modal names the next scheduled run and offers keeping or dropping it. Both
        facts travel on the trigger, so the modal cannot be built from a job whose data
        attributes went missing."""
        sync = self._row('Account sync')
        self.assertIn('data-act="run"', sync)
        self.assertIn('data-skip-url="/api/jobs/skip/sync_1"', sync)
        self.assertIn('data-next-run="Aug 04, 2026 03:00 AM (in 8 hours)"', sync)
        self.assertIn('data-name="Account sync: provider-one"', sync)
        self.assertIn('data-keep-prompt="1"', self._row('Post-processing'))
        waiting = self._row('Health check: Waiting')
        self.assertIn('data-waiting="1">Cancel waiting run</button>', waiting)
        self.assertNotIn('<div class="menu pop-left"><div class="sep">', waiting, 'a menu opens on a separator')
        self.assertIn('>Cancel scheduled run</button>', self._row('Record: The Bear'))
        self.assertIn('<a href="/recordings/12">Edit</a>', self._row('Record: The Bear'))
        self.assertIn('<a href="/settings?q=sync">Settings</a>', sync)

    def test_no_blocking_browser_dialog_survives(self):
        """DESIGN.md 3.12/4: confirm() and alert() are gone, and the modal's
        buttons are verb-named. The two prompts this replaced overloaded Cancel
        to mean "run it, and drop the schedule", which is the opposite of what a
        Cancel button says."""
        with open(os.path.join(REPO, 'static/js/jobs.js'), encoding='utf-8') as fh:
            js = fh.read()
        # The comments explain what was removed and name it, so they are stripped
        # before the assertion - otherwise the file documenting the fix fails it.
        code = re.sub(r'//[^\n]*', '', re.sub(r'/\*.*?\*/', '', js, flags=re.S))
        self.assertNotIn('confirm(', code)
        self.assertNotIn('alert(', code)
        self.assertIn('buildModal(', js)
        for label in ('Run and keep it', 'Run and drop the schedule',
                      'Run and skip the next one', 'Run and keep the next one',
                      'Skip it', 'Cancel the run'):
            self.assertIn(label, js)

    def test_the_schedule_keeps_room_on_a_narrow_desktop(self):
        """dev/docs/BUGS.md 2026-12-21 @ 11:48:46 AM: at 1024 wide the fixed columns (36%,
        130px, 200px, 64px) left Schedule about 71px of a 727px table, its words broken
        mid-word. Under 1280 the fixed columns leave Schedule at least 170px of a 727px table."""
        style = _style(self.html)

        def widths(block):
            found = dict(re.findall(r'\.jb-c-(name|type|next|menu) \{ width: (\d+)(?:%|px)', block))
            return {k: int(v) for k, v in found.items()}

        def media(head):
            if head not in style:
                return ''
            block = style[style.index(head):]
            return block[:block.index('\n}')]
        # What applies at 1024: the desktop widths, then any a narrower desktop rule overrides.
        w = {**widths(media('@media (min-width: 961px)')),
             **widths(media('@media (min-width: 961px) and (max-width: 1279px)'))}
        room = 727 * (1 - w['name'] / 100) - w['type'] - w['next'] - w['menu']
        self.assertGreaterEqual(room, 170)
        # dev/docs/BUGS.md 2026-12-21, the Jobs table at 961: the kebab and its cell's padding
        # take 54px, and a 48px column let the button run past the table's edge.
        self.assertGreaterEqual(w['menu'], 56)

    def test_the_page_script_is_a_file_not_an_inline_block(self):
        self.assertIn('js/jobs.js', self.html)
        self.assertIn('js/plain-table.js', self.html)
        self.assertNotIn('function runJob', self.html)

    def test_nothing_is_hidden_at_a_breakpoint(self):
        """An old media query display:none'd the Type and Schedule columns below 600px; a
        phone card carries their words instead."""
        style = _style(self.html)
        self.assertNotIn('display: none', style)
        self.assertNotIn('nth-child', style)

    def test_the_empty_state_is_the_shared_component_with_a_way_out(self):
        """One line of text plus a way out when an action exists."""
        with mock.patch('app.routes.jobs._build_job_list', return_value=[]):
            card = jobs_render.jobs_card(self.client.get('/jobs').get_data(as_text=True))
        self.assertIn('<div class="empty-state">', card)
        self.assertIn('btn btn-primary', card.split('<div class="empty-state">')[1])

    def test_no_em_dash_in_the_template_or_its_script(self):
        """CLAUDE.md: no em dashes. The old actions cell rendered two."""
        for path in ('templates/jobs.html', 'static/js/jobs.js'):
            with open(os.path.join(REPO, path), encoding='utf-8') as fh:
                self.assertNotIn('—', fh.read(), path)
        self.assertNotIn('\u2014', self.card)
