"""The Channel groups list (/channel-groups) against the redesign that rebuilt it.

`dev/docs/design/standard.md` governs this page since dev/changelog/1967 (DESIGN.md §14 for
the model it shows). Each case is one of the calls that rebuild made or kept:

  * One card, a band a section ("In the TV Guide", "Not in the guide"), a row a group
    (3.3, 4.8). No row is a card of its own and none opens in place (round 5 of
    mockup 88): a row opens its group's page.
  * A row is the band row (4.9): the logo of the channel a recording starts on, the name
    over one line of words, the last check as a bar with its counts and the schedule in
    words (4.25), then the score, Test and the menu. No pills on a desktop row.
  * A group carries exactly one health check, so the row names its one schedule, every
    state `_check_state` enumerates has a branch, and nothing on the page creates a check
    (dev/changelog/1077, 1078).
  * The TV Guide's own check is not a row here (it lives on the TV Guide); what it covers
    of a group is said on that group's row only while it will run (dev/changelog/1068).
  * The phone card carries the format lock and the menu (mockup 88, round 5).

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_groups_page_conformance
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app.database import ChannelGroup, OnDemandTestJob  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(REPO, 'templates', 'channels', 'groups.html')
STYLE = os.path.join(REPO, 'static', 'css', 'style.css')


def _read(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


class _Base(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.client = self.t.client
        self.acc = seed.make_account()

    def tearDown(self):
        self.t.cleanup()

    def _group(self, name='Group A', **kw):
        ch = seed.make_channel(self.acc, name=f'{name} feed')
        grp = seed.make_group(name=name, members=[ch], in_guide=kw.pop('in_guide', False), **kw)
        db.session.commit()
        return grp

    def _html(self):
        resp = self.client.get('/channel-groups')
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def _row(self, html, grp):
        start = html.index(f'class="band-row" data-group="{grp.id}"')
        end = html.find('class="band-row"', start + 1)
        if end == -1:
            end = html.index('id="grp-empty"', start)
        return html[start:end]


class LayoutTests(_Base):
    """One card, a band a section, a row a group."""

    def test_the_page_header_and_its_one_action(self):
        html = self._html()
        head = html[html.index('class="page-head"'):html.index('id="grp-stats"')]
        self.assertIn('<h1>Channel groups</h1>', head)
        self.assertIn('class="page-lede">Record from several channels as one', head)
        self.assertEqual(1, head.count('btn-primary'))
        self.assertIn('New group</button>', head)

    def test_four_big_numbers(self):
        self._group(name='Checker')
        self._group(name='Guide group', in_guide=True)
        html = self._html()
        stats = html[html.index('id="grp-stats"'):html.index('id="grp-card"')]
        self.assertEqual(4, stats.count('class="mtile'))
        self.assertIn('<div class="m-k">Groups</div><div class="m-v">2</div>', stats)
        self.assertIn('<div class="m-k">In the TV Guide</div><div class="m-v">1</div>', stats)
        self.assertIn('<div class="m-k">Channels in groups</div><div class="m-v">2</div>', stats)

    def test_one_card_with_its_list_bar_and_bands(self):
        self._group(name='Out one')
        self._group(name='In one', in_guide=True)
        html = self._html()
        card = html[html.index('id="grp-card"'):html.index('window.GROUPS_CONFIG')]
        self.assertIn('class="card band-list"', html)
        self.assertIn('class="toolbar list-bar"', card)
        self.assertIn('placeholder="Find a group or channel"', card)
        for quick in ('all', 'guide', 'attn', 'check'):
            self.assertIn(f'data-quick="{quick}"', card)
        self.assertIn('class="chip chip-add" data-menu', card)
        self.assertIn('id="grp-sort-btn"', card)
        self.assertLess(card.index('data-section="in"'), card.index('data-section="out"'))
        self.assertIn('<b class="band-name">In the TV Guide</b>', card)
        self.assertIn('<b class="band-name">Not in the guide</b>', card)

    def test_a_band_with_no_groups_is_not_drawn(self):
        self._group(name='Only out')
        html = self._html()
        self.assertNotIn('data-section="in"', html)
        self.assertIn('data-section="out"', html)

    def test_no_row_is_a_card_and_none_opens_in_place(self):
        grp = self._group(name='Flat')
        html = self._html()
        for gone in ('grp-item', 'grp-expand', 'grp-detail', 'grp-mtable', 'sec-head',
                     'grp-list-compact', 'data-expand'):
            self.assertNotIn(gone, html)
        self.assertIn(f'data-href="/channel-groups/{grp.id}"', self._row(html, grp))

    def test_the_automatic_check_is_not_a_row(self):
        html = self._html()
        sys_grp = ChannelGroup.query.filter_by(is_system=True).one()
        self.assertNotIn(f'data-group="{sys_grp.id}"', html)

    def test_the_old_lists_css_is_gone(self):
        css = _read(STYLE)
        for gone in ('.grp-check-chip', '.grp-maccts', '.grp-mrow', '.grp-best',
                     '.group-list-fmt', '.grp-check-results'):
            self.assertNotIn(gone, css)


class RowTests(_Base):
    """The band row: words, not pills."""

    def test_the_row_reads_lead_name_words_check_and_actions(self):
        grp = self._group(name='Shape')
        row = self._row(self._html(), grp)
        order = [row.index(c) for c in ('class="row-lead"', 'class="row-main"',
                                        'class="row-check', 'class="row-acts"')]
        self.assertEqual(order, sorted(order))
        self.assertIn('class="logo-tile', row)
        self.assertIn('<span>1 channel</span>', row)
        self.assertIn('class="stackbar sm"', row)

    def test_no_pill_on_the_desktop_row(self):
        """Round 1 of mockup 88: too many pills. Chips belong to the phone card alone."""
        grp = self._group(name='Pill free', format_strategy='manual',
                          format_resolution='1920x1080', format_fps=60)
        row = self._row(self._html(), grp)
        desk = row[:row.index('class="row-chips')]
        self.assertNotIn('class="badge', desk.replace('class="badge b-running', ''))

    def test_a_health_check_only_group_says_so(self):
        ch = seed.make_channel(self.acc, name='Quiet feed')
        grp = seed.make_group(name='Quiet', members=[ch], in_guide=False, disabled=[ch.id])
        db.session.commit()
        row = self._row(self._html(), grp)
        self.assertIn('<span>Health check only</span>', row)
        self.assertIn('data-records="0"', row)

    def test_a_locked_format_shows_on_the_row_and_the_phone_card(self):
        grp = self._group(name='Locked', format_strategy='manual',
                          format_resolution='1280x720', format_fps=60)
        row = self._row(self._html(), grp)
        chips = row[row.index('class="row-chips'):row.index('class="row-acts"')]
        self.assertIn('data-icon="locked"', chips)
        self.assertIn('class="badge b-neutral"', chips)

    def test_the_score_is_a_band_tint(self):
        grp = self._group(name='Scored')
        g = db.session.get(ChannelGroup, grp.id)
        g.health_score = 93
        g.health_score_sample_count = 5
        db.session.commit()
        acts = self._row(self._html(), grp)
        acts = acts[acts.index('class="row-acts"'):]
        self.assertRegex(acts, r'<span class="h-mini hb-great tip-plain"[^>]*>93</span>')

    def test_a_score_from_too_few_recordings_is_faded(self):
        grp = self._group(name='Early')
        g = db.session.get(ChannelGroup, grp.id)
        g.health_score = 70
        g.health_score_sample_count = 1
        db.session.commit()
        self.assertIn('hs-early', self._row(self._html(), grp))

    def test_the_menu_opens_first_and_never_ends_in_an_ellipsis(self):
        grp = self._group(name='Menu group')
        row = self._row(self._html(), grp)
        menu = row[row.index('<div class="menu">'):]
        labels = [x.strip() for x in re.findall(r'>([^<>]+)</(?:button|a)>', menu) if x.strip()]
        self.assertEqual(labels[0], 'Open')
        for label in labels:
            self.assertFalse(label.endswith(('...', '…')), label)


class CheckWordsTests(_Base):
    """One schedule for the group's one check, named in words."""

    def _when(self, grp):
        row = self._row(self._html(), grp)
        when = row[row.index('class="row-check-when"'):row.index('class="row-chips')]
        m = re.search(r'data-check-state="([a-z]+)"[^>]*>(.*?)</span>\s*(?:<a|</div>)', when, re.S)
        self.assertIsNotNone(m, f'{grp.name} names no schedule')
        return m.group(1), re.sub(r'<[^>]+>', '', m.group(2)).strip()

    def test_no_schedule(self):
        grp = self._group(name='Unscheduled')
        seed.set_check(grp, status='QUEUED')
        db.session.commit()
        self.assertEqual(('none', 'Health check not scheduled'), self._when(grp))

    def test_a_completed_one_off_reads_as_no_schedule(self):
        grp = self._group(name='Finished')
        seed.set_check(grp, status='COMPLETED')
        db.session.commit()
        self.assertEqual(('none', 'Health check not scheduled'), self._when(grp))

    def test_a_recurrence_says_scheduled_and_keeps_its_cadence_in_the_tip(self):
        grp = self._group(name='Nightly group')
        seed.set_check(grp, status='SCHEDULED', recurring=True, recur_day=0,
                       recur_hour=3, recur_minute=0)
        db.session.commit()
        state, words = self._when(grp)
        self.assertEqual('recur', state)
        self.assertEqual('Health check scheduled', words)
        # The cadence is the tooltip's, where a long label cannot be cut off on the row.
        self.assertIn('Every day at 3:00', self._row(self._html(), grp))

    def test_a_paused_recurrence_names_paused_once(self):
        grp = self._group(name='Paused group')
        seed.set_check(grp, status='SCHEDULED', recurring=True, recur_day=0,
                       recur_hour=3, recur_minute=0, recur_paused=True)
        db.session.commit()
        state, words = self._when(grp)
        self.assertEqual('paused', state)
        self.assertEqual('Health check paused', words)

    def test_a_one_off_still_ahead_names_when(self):
        from datetime import datetime, timedelta
        grp = self._group(name='One time group')
        seed.set_check(grp, status='SCHEDULED', recurring=False,
                       scheduled_start_time=datetime.utcnow() + timedelta(days=1))
        db.session.commit()
        state, words = self._when(grp)
        self.assertEqual('once', state)
        self.assertEqual('Health check scheduled', words)

    def test_a_cancelled_check(self):
        grp = self._group(name='Cancelled group')
        seed.set_check(grp, status='CANCELLED')
        db.session.commit()
        self.assertEqual(('cancelled', 'Health check cancelled'), self._when(grp))

    def test_a_running_check(self):
        grp = self._group(name='Running group')
        seed.set_check(grp, status='RUNNING')
        db.session.commit()
        self.assertEqual(('running', 'Running'), self._when(grp))

    def test_every_state_the_route_names_has_a_branch_in_the_template(self):
        """The enumeration lives in one place; the template renders it. A state added there
        without a branch here falls into the unknown state, which is loud - this case is what
        makes that a deliberate choice rather than an oversight."""
        from app.routes.channel_groups import _check_state
        import inspect
        src_fn = inspect.getsource(_check_state)
        body = src_fn[src_fn.index('"""', src_fn.index('"""') + 3):]
        states = set(re.findall(r"'([a-z]+)'", body))
        rendered = set(re.findall(r"c\.state == '([a-z]+)'", _read(TEMPLATE)))
        self.assertEqual(states, rendered,
                         'the words and _check_state() disagree about what states exist')

    def test_the_check_bar_counts_the_groups_last_check(self):
        grp = self._group(name='Barred')
        row = self._row(self._html(), grp)
        self.assertIn('0 worked, 0 failed, 1 not checked.', row)
        self.assertIn('<span class="row-check-n">0 work</span>', row)
        self.assertNotIn('not monitored', row)


class NumbersTests(_Base):
    """Every number on the page is one its filter can show (CLAUDE.md principle 1)."""

    def _checked(self, name, check_status, results):
        """A group whose own check is `check_status` and whose last run gave `results`, a
        ChannelTest status per channel."""
        chans = [seed.make_channel(self.acc, name=f'{name} {i}') for i in range(len(results))]
        grp = seed.make_group(name=name, members=chans, in_guide=False)
        db.session.flush()
        seed.set_check(grp, status=check_status)
        for ch, status in zip(chans, results):
            seed.make_channel_test(ch, all_null=False, status=status, job_id=grp.check.id)
        db.session.commit()
        return grp

    def _stat(self, html, label):
        m = re.search(r'<div class="m-k">%s</div><div class="m-v">(\d+)</div>' % re.escape(label), html)
        return int(m.group(1))

    def test_the_bar_counts_works_and_failures(self):
        grp = self._checked('Mixed bag', 'COMPLETED', ['COMPLETED', 'FAILED', 'COMPLETED'])
        row = self._row(self._html(), grp)
        self.assertIn('<span class="row-check-n">2 work · <b class="text-danger">1 failed</b></span>', row)
        self.assertIn('2 worked, 1 failed, 0 not checked, of 3 channels.', row)

    def test_a_cancelled_check_with_failures_still_needs_attention(self):
        """The Failed number opens Needs attention, so every group it counts is one that
        filter shows, whatever state the check is in now."""
        grp = self._checked('Stopped', 'CANCELLED', ['FAILED', 'COMPLETED'])
        html = self._html()
        self.assertEqual(1, self._stat(html, 'Failed their last check'))
        self.assertIn('data-attn="1"', self._row(html, grp))
        bar = html[html.index('id="grp-quick"'):html.index('id="filter-chips"')]
        self.assertRegex(bar, r'data-quick="attn"[^>]*>Needs attention <span class="chip-n">1</span>')

    def test_an_empty_group_is_not_health_check_only(self):
        grp = seed.make_group(name='Empty', members=[], in_guide=False)
        db.session.commit()
        html = self._html()
        self.assertIn('data-check-only="0"', self._row(html, grp))
        self.assertIn('<div class="m-s">0 only check their channels</div>', html)

    def test_two_accounts_of_one_name_are_two_accounts(self):
        other = seed.make_account(name=self.acc.name)
        a = seed.make_channel(self.acc, name='Twin one')
        b = seed.make_channel(other, name='Twin two')
        seed.make_group(name='Twins', members=[a, b], in_guide=False)
        db.session.commit()
        self.assertIn('<div class="m-s">On 2 accounts</div>', self._html())


class NoCreateCheckControlTests(_Base):
    """Nothing on this page creates a health check."""

    def test_no_control_adds_a_check(self):
        self._group(name='Pill free')
        html = self._html()
        self.assertNotIn('+ Add health check', html)
        self.assertNotIn('data-act="create-check"', html)

    def test_the_menu_schedules_through_the_groups_own_settings(self):
        grp = self._group(name='Menu group')
        row = self._row(self._html(), grp)
        self.assertIn(f'/channel-groups/{grp.id}?settings=check', row)
        self.assertIn('>Schedule health check<', row)

    def test_test_now_is_one_verb_and_never_names_the_check(self):
        grp = self._group(name='Verb group')
        seed.set_check(grp, name='Some Check Name')
        db.session.commit()
        row = self._row(self._html(), grp)
        self.assertEqual(1, row.count('>Test now<'))
        self.assertEqual(2, row.count(f'data-act="run-check" data-group="{grp.id}"'),
                         'the row\'s Test button and its menu item, one action')
        drawn = re.sub(r'data-payload="[^"]*"', '', row)
        self.assertNotIn('Some Check Name', drawn)
        self.assertNotIn('Run now', drawn)


class CoverageWordsTests(_Base):
    """The TV Guide's check reaches the channel serving a group; said while it will run."""

    def _covered(self):
        job = OnDemandTestJob.query.filter_by(is_system=True).one()
        job.status = 'SCHEDULED'
        job.recurring = True
        job.recur_day = 0
        job.recur_hour = 2
        job.recur_minute = 0
        job.recur_paused = False
        guide_ch = seed.make_channel(self.acc, name='Covered feed', in_guide=True,
                                     test_enabled=True)
        grp = seed.make_group(name='Covered group', members=[guide_ch], in_guide=False)
        db.session.commit()
        return grp

    def test_a_live_automatic_check_is_named_and_linked(self):
        grp = self._covered()
        sys_grp = ChannelGroup.query.filter_by(is_system=True).one()
        row = self._row(self._html(), grp)
        self.assertRegex(row, r'<a class="grp-cover[^"]*" href="/channel-groups/%d"[^>]*>'
                              r'\+ TV Guide check</a>' % sys_grp.id)

    def test_an_unscheduled_automatic_check_claims_nothing(self):
        grp = self._covered()
        job = OnDemandTestJob.query.filter_by(is_system=True).one()
        job.status = 'QUEUED'
        job.recurring = False
        db.session.commit()
        self.assertNotIn('grp-cover', self._row(self._html(), grp))


class FilterTests(_Base):
    """§14.6: the Health check dimension reads the group's own schedule."""

    def _dim(self, grp):
        return re.search(r'data-check="([a-z]+)"', self._row(self._html(), grp)).group(1)

    def test_a_running_recurrence_still_files_under_recur(self):
        grp = self._group(name='Busy recur group')
        seed.set_check(grp, status='RUNNING', recurring=True, recur_day=0,
                       recur_hour=3, recur_minute=0)
        db.session.commit()
        self.assertEqual('recur', self._dim(grp))

    def test_a_group_with_no_schedule_of_its_own_files_under_none(self):
        """Even when the automatic check covers a member on its behalf."""
        guide_ch = seed.make_channel(self.acc, name='Covered feed', in_guide=True,
                                     test_enabled=True)
        grp = seed.make_group(name='Uncovered group', members=[guide_ch], in_guide=False)
        db.session.commit()
        self.assertEqual('none', self._dim(grp))

    def test_the_quick_chips_count_what_they_show(self):
        self._group(name='Guide one', in_guide=True)
        ch = seed.make_channel(self.acc, name='Quiet feed')
        seed.make_group(name='Quiet', members=[ch], in_guide=False, disabled=[ch.id])
        db.session.commit()
        html = self._html()
        bar = html[html.index('id="grp-quick"'):html.index('id="filter-chips"')]
        self.assertRegex(bar, r'data-quick="all"[^>]*>All <span class="chip-n">2</span>')
        self.assertRegex(bar, r'data-quick="guide"[^>]*>In the guide <span class="chip-n">1</span>')
        self.assertRegex(bar, r'data-quick="check"[^>]*>Health check only <span class="chip-n">1</span>')


if __name__ == '__main__':
    unittest.main()
