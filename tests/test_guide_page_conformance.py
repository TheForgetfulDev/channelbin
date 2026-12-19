"""The TV Guide in the redesign's look (approved mockup 105, dev/changelog/2116).

The page's markup against the approved design: the grid in one card with its status bar as
the card's foot, the list bar with Filter in place of the old Tags and Length panels and the
Search all button, the line that offers the whole guide while searching or filtering, the
readout with no caret line, a row's left edge left to its health band (no account color and
no account legend), and the empty guide on the shared empty state. A channel's What's on is
held to the same Filter and line. The old markup is asserted gone, so a revert of the
template fails here.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(*parts):
    with open(os.path.join(REPO, *parts)) as fh:
        return fh.read()


class GuidePageTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.t = make_test_app()
        cls.ctx = cls.t.app.app_context()
        cls.ctx.push()
        acct = seed.make_account()
        cls.ch = seed.make_channel(acct, stream_id=1, name='Fox Sports 1', in_guide=True)
        seed.make_group(name='FS1', members=[cls.ch], in_guide=True)
        # A listing, so the channel page draws its What's on toolbar at all.
        seed.make_epg_entry(cls.ch)
        db.session.commit()
        cls.html = cls.t.client.get('/guide').get_data(as_text=True)
        cls.detail = cls.t.client.get(f'/channels/{cls.ch.id}').get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()
        cls.t.cleanup()

    def test_the_grid_and_its_status_bar_are_one_card(self):
        card = re.search(r'<section class="guide-card" id="guide-card">(.*?)</section>',
                         self.html, re.S)
        self.assertIsNotNone(card)
        self.assertIn('class="guide-outer"', card.group(1))
        self.assertIn('class="guide-statusbar"', card.group(1))

    def test_filter_replaces_tags_length_and_search_all(self):
        for gone in ('tag-filter-wrap', 'dur-filter-wrap', 'btn-airing-search',
                     'tag-filter-panel', 'dur-filter-panel'):
            self.assertNotIn(gone, self.html, gone)
        self.assertIn('id="guide-fchips"', self.html)
        self.assertRegex(self.html, r'id="guide-filter-add"[^>]*data-menu')
        self.assertIn('id="guide-fmenu"', self.html)

    def test_the_filter_bar_loads_before_the_guide(self):
        fb = self.html.index('js/filter-bar.js')
        self.assertLess(fb, self.html.index('js/guide.js'))

    def test_the_search_whole_guide_line_starts_hidden_with_its_address(self):
        line = re.search(r'<div class="guide-searchall"[^>]*>', self.html)
        self.assertIsNotNone(line)
        self.assertIn('hidden', line.group(0))
        self.assertIn('data-scope="guide"', line.group(0))
        self.assertRegex(line.group(0), r'data-url="/channels\?[^"]*grain=airings')

    def test_the_tags_reach_the_filter_as_boot_json(self):
        self.assertIn('<script type="application/json" id="guide-tags">', self.html)

    def test_the_readout_has_no_caret_line(self):
        self.assertNotIn('timenav-readout-caret', self.html)

    def test_the_toolbar_carries_no_cluster_labels(self):
        toolbar = self.html[self.html.index('id="guide-toolbar"'):self.html.index('id="guide-card"')]
        self.assertNotIn('guide-cluster-label', toolbar)

    def test_no_row_takes_its_accounts_color_and_no_account_legend(self):
        rows = re.findall(r'<div class="guide-channel-row[^>]*>', self.html)
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn('border-left-color', row)
        foot = self.html[self.html.index('class="guide-statusbar"'):]
        self.assertNotIn('guide-legend-dot', foot[:foot.index('</section>')])

    def test_a_channels_whats_on_takes_the_same_filter_and_line(self):
        self.assertNotIn('cd-epg-btn', self.detail)
        self.assertNotIn('tag-filter-wrap', self.detail)
        self.assertIn('id="guide-fchips"', self.detail)
        line = re.search(r'<div class="guide-searchall"[^>]*>', self.detail)
        self.assertIsNotNone(line)
        self.assertIn('data-scope="channel"', line.group(0))
        self.assertLess(self.detail.index('js/filter-bar.js'), self.detail.index('js/guide.js'))


class GuideHealthCheckTabTests(unittest.TestCase):
    """The guide's own health check is a tab beside the grid, not a header button (mockup
    105, dev/changelog/2118): tabs with addresses, the pane with its schedule, last runs and
    what the last run tested, and Paused on the tab while its schedule is paused."""

    @classmethod
    def setUpClass(cls):
        from datetime import datetime, timedelta
        from app.database import ChannelGroup, JobRun
        cls.t = make_test_app()
        cls.ctx = cls.t.app.app_context()
        cls.ctx.push()
        acct = seed.make_account()
        a = seed.make_channel(acct, stream_id=1, name='Fox Sports 1', in_guide=True)
        b = seed.make_channel(acct, stream_id=2, name='NBC', in_guide=True)
        group = ChannelGroup.query.filter_by(is_system=True).one()
        cls.job = seed.set_check(group, status='SCHEDULED', recurring=True, recur_day=0,
                                 recur_hour=3, recur_minute=0, recur_paused=True)
        t0 = datetime.utcnow() - timedelta(hours=5)
        db.session.add(JobRun(job_id=f'od_job_{cls.job.id}', started_at=t0,
                              finished_at=t0 + timedelta(minutes=4, seconds=10), outcome='SUCCESS'))
        seed.make_channel_test(a, all_null=False, status='COMPLETED', job_id=cls.job.id,
                               quality_score=91, test_started_at=t0 + timedelta(seconds=5))
        seed.make_channel_test(b, all_null=False, status='FAILED', job_id=cls.job.id,
                               error_detail='Connection refused\nmore', test_started_at=t0 + timedelta(minutes=2))
        # Outside every run window: not counted.
        seed.make_channel_test(b, all_null=False, status='FAILED', job_id=cls.job.id,
                               test_started_at=t0 - timedelta(days=30))
        db.session.commit()
        cls.html = cls.t.client.get('/guide').get_data(as_text=True)
        cls.on_check = cls.t.client.get('/guide?tab=check').get_data(as_text=True)

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()
        cls.t.cleanup()

    def test_no_header_button_and_two_tabs(self):
        self.assertNotIn('btn-guide-check', self.html)
        self.assertIn('id="guide-tabs"', self.html)
        self.assertRegex(self.html, r'data-tab="guide"[^>]*>Guide <span class="count">2</span>')
        self.assertIn('data-tab="check"', self.html)

    def test_paused_shows_on_the_tab_and_in_a_banner(self):
        self.assertIn('class="count count-warn" id="guide-check-paused">Paused<', self.html)
        self.assertIn('id="guide-check-banner"', self.html)
        self.assertIn('data-gc-act="resume-schedule"', self.html)

    def test_the_guide_tab_hides_the_pane_and_the_check_tab_hides_the_grid(self):
        self.assertRegex(self.html, r'id="guide-check-pane" hidden')
        self.assertRegex(self.on_check, r'id="guide-toolbar" hidden')
        self.assertRegex(self.on_check, r'id="guide-card" hidden')
        self.assertNotRegex(self.on_check, r'id="guide-check-pane" hidden')

    def test_last_runs_count_the_tests_inside_the_run(self):
        self.assertIn('1 of 2 played', self.on_check)
        self.assertIn('Took 4m', self.on_check)

    def test_what_the_last_run_tested_names_each_channel_and_its_first_error_line(self):
        self.assertIn('Fox Sports 1', self.on_check)
        self.assertIn('Connection refused', self.on_check)
        self.assertNotIn('more</div>', self.on_check)
        self.assertIn('>91</span>', self.on_check)

    def test_its_full_page_and_actions(self):
        self.assertIn(f'href="/channel-groups/{self.job.group_id}" id="guide-check-full"', self.on_check)
        for act in ('start', 'schedule'):
            self.assertIn(f'data-gc-act="{act}"', self.on_check)
        self.assertIn('id="gc-schedule-fields"', self.on_check)
        self.assertIn('js/guide-check.js', self.on_check)


class OtherAccountsGuideRowWordsTests(unittest.TestCase):
    """A guide row is the provider channel's (dev/changelog/2043), drawn as its lead carrier:
    another account's copy is "In Guide" too, and its page names the row the guide draws
    (dev/changelog/2118)."""

    @classmethod
    def setUpClass(cls):
        from app.database import ProviderChannel
        cls.t = make_test_app()
        cls.ctx = cls.t.app.app_context()
        cls.ctx.push()
        lead = seed.make_channel(seed.make_account(name='alpha'), stream_id=1, name='ESPN East', in_guide=True)
        copy = seed.make_channel(seed.make_account(name='beta'), stream_id=1, name='ESPN (beta)', in_guide=True)
        pc_id = seed.one_stream(lead, copy)
        db.session.get(ProviderChannel, pc_id).lead_channel_id = lead.id
        db.session.commit()
        cls.copy_page = cls.t.client.get(f'/channels/{copy.id}').get_data(as_text=True)
        cls.lead_page = cls.t.client.get(f'/channels/{lead.id}').get_data(as_text=True)
        cls.lead_id = lead.id

    @classmethod
    def tearDownClass(cls):
        cls.ctx.pop()
        cls.t.cleanup()

    def test_the_copys_page_names_the_drawn_row_and_its_account(self):
        self.assertIn('drawn as ESPN East on alpha', self.copy_page)
        self.assertIn(f'href="/channels/{self.lead_id}">ESPN East</a>', self.copy_page)

    def test_the_drawn_rows_own_page_says_nothing_more(self):
        self.assertNotIn('drawn as ESPN', self.lead_page)


class GuideEpgPayloadTests(unittest.TestCase):
    """Filter's Account and Provider read the accounts by id: two accounts may share a name."""

    def test_the_payload_names_each_account_and_its_provider(self):
        t = make_test_app()
        try:
            with t.app.app_context():
                a1 = seed.make_account(name='Same')
                a2 = seed.make_account(name='Same')
                ch = seed.make_channel(a1, stream_id=1, name='One', in_guide=True)
                db.session.commit()
                data = t.client.get('/api/guide/epg?start=2026-01-01T00:00:00'
                                    '&end=2026-01-02T00:00:00').get_json()
                accts = data['accounts']
                self.assertEqual({accts[str(a1.id)]['name'], accts[str(a2.id)]['name']}, {'Same'})
                self.assertIsNone(accts[str(a1.id)]['provider'])
                row = next(c for c in data['channels'] if c['id'] == ch.id)
                self.assertEqual(row['account_id'], a1.id)
        finally:
            t.cleanup()


    def test_a_group_row_matches_every_account_of_a_channel_it_can_record_from(self):
        """Mockup 105, dev/changelog/2118: Account is the second account lights a group whose
        second channel is on it; not one whose channel there has Recording off, nor one that
        turned that account off for the channel."""
        from app.database import ChannelGroupMemberAccountOff
        t = make_test_app()
        try:
            with t.app.app_context():
                a1 = seed.make_account(name='first')
                a2 = seed.make_account(name='second')
                a3 = seed.make_account(name='third')
                x = seed.make_channel(a1, stream_id=1, name='X')
                y = seed.make_channel(a2, stream_id=2, name='Y')
                z = seed.make_channel(a3, stream_id=3, name='Z')
                both = seed.make_group(name='Both', members=[x, y])
                off = seed.make_group(name='Recording off', members=[x, z])
                db.session.flush()
                for m in off.memberships:
                    if m.provider_channel_id == z.provider_channel_id:
                        m.recording_enabled = False
                cut = seed.make_group(name='Account off', members=[x, y])
                db.session.flush()
                m = next(m for m in cut.memberships if m.provider_channel_id == y.provider_channel_id)
                db.session.add(ChannelGroupMemberAccountOff(member_id=m.id, account_id=a2.id))
                db.session.commit()
                data = t.client.get('/api/guide/epg?start=2026-01-01T00:00:00'
                                    '&end=2026-01-02T00:00:00').get_json()
                ids = {c['id']: c['filter_account_ids'] for c in data['channels']}
                self.assertEqual(ids[f'g{both.id}'], sorted([a1.id, a2.id]))
                self.assertEqual(ids[f'g{off.id}'], [a1.id])
                self.assertEqual(ids[f'g{cut.id}'], [a1.id])
        finally:
            t.cleanup()


class GuideEmptyPageTests(unittest.TestCase):

    def test_no_accounts_is_the_shared_empty_state_with_one_secondary_header_action(self):
        t = make_test_app()
        try:
            html = t.client.get('/guide').get_data(as_text=True)
        finally:
            t.cleanup()
        self.assertRegex(html, r'<div class="empty-state guide-empty-state">\s*<span class="icon-tile')
        self.assertIn('Add an account to fill your guide', html)
        self.assertIn('Add manual recording', html)
        self.assertNotIn('+ Add Manual Recording', html)
        self.assertNotRegex(html, r'id="btn-manual-record" class="btn btn-primary"')


class GuideCssTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.css = _read('static', 'css', 'guide.css')

    def test_the_old_panels_and_the_group_square_have_no_rules(self):
        for gone in ('.tag-filter', '.dur-filter', 'is-grouplogo', 'timenav-readout-caret',
                     '#btn-airing-search'):
            self.assertNotIn(gone, self.css, gone)

    def test_the_logo_sits_on_the_light_tile(self):
        tile = re.search(r'\n\.guide-logo-tile \{([^}]*)\}', self.css)
        self.assertIn('background: var(--logo-tile)', tile.group(1))

    def test_the_card_clips_without_becoming_a_scroll_container(self):
        """overflow: hidden would stop the grid's header sticking."""
        card = re.search(r'\n\.guide-card \{([^}]*)\}', self.css)
        self.assertIn('overflow: clip', card.group(1))


if __name__ == '__main__':
    unittest.main()
