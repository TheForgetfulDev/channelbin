"""Get started (templates/get_started.html) against design/standard.md 4.34 and its approved
mockup (dev/mockups/107-get-started.html): the page header's one line, the two step cards as
band lists, the folded finished steps, the notices as banners, and the old page's own classes
gone. What each step says is tests/test_setup_steps.py's.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_get_started_page_conformance
"""
import os
import re
import sys
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, examples, readiness, setup_steps  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support.readiness import patched, result  # noqa: E402
from tests.support.seed import make_account, make_channel, make_recording  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MACHINE_READY = {cid: result(readiness.READY, f'{cid} fine') for cid in setup_steps.MACHINE_CHECKS}


def _css():
    with open(os.path.join(REPO, 'static', 'css', 'style.css'), encoding='utf-8') as f:
        return f.read()


class _Case(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.addCleanup(self.t.cleanup)

    def get(self):
        with patched(**MACHINE_READY):
            return self.t.app.test_client().get('/get-started').get_data(as_text=True)

    def part(self, html, part_id):
        m = re.search(rf'<section class="[^"]*" id="{part_id}">.*?</section>', html, re.S)
        self.assertIsNotNone(m, f'no {part_id} card')
        return m.group(0)

    def finish_setup(self):
        acc = make_account(name='Northwind TV', last_sync_at=datetime.utcnow(), channel_count=48)
        ch = make_channel(acc, name='Northwind News HD', in_guide=True)
        make_recording(status='COMPLETED', channel_id=ch.id)
        db.session.commit()


class NewInstallTests(_Case):
    def test_the_header_is_the_shared_one_with_the_count_as_its_line(self):
        html = self.get()
        self.assertIn('<div class="page-head" id="gs-head">', html)
        self.assertIn('<p class="page-lede">1 of 4 steps done.</p>', html)
        self.assertIn('data-about-open', html)

    def test_each_step_card_is_one_band_list_with_an_icon_tile_and_a_count(self):
        html = self.get()
        core = self.part(html, 'gs-steps')
        optional = self.part(html, 'gs-next')
        self.assertIn('class="card band-list"', core)
        self.assertIn('class="card band-list"', optional)
        self.assertRegex(core, r'<span class="icon-tile it-blue"')
        self.assertIn('<span class="cnt">1 of 4</span>', core)
        self.assertIn('<span class="cnt">optional</span>', optional)
        self.assertEqual(len(re.findall(r'<div class="band-row gs-step ', core)), 4)
        self.assertEqual(len(re.findall(r'<div class="band-row gs-step ', optional)), 4)
        self.assertNotIn('>Optional<', html, 'the per-step tag went: the card says it once')

    def test_the_bar_says_how_many_steps_are_done(self):
        core = self.part(self.get(), 'gs-steps')
        self.assertRegex(core, r'role="progressbar" aria-label="Setup steps done"\s+aria-valuemin="0"'
                               r' aria-valuemax="4" aria-valuenow="1"')
        self.assertIn('style="width: 25%"', core)

    def test_the_examples_offer_is_inside_the_account_step(self):
        core = self.part(self.get(), 'gs-steps')
        account = core[core.index('data-step="account"'):core.index('data-step="machine"')]
        self.assertIn('<div class="gs-try" id="gs-try">', account)

    def test_an_empty_row_of_buttons_is_truly_empty(self):
        """A phone hides it with :empty, which whitespace inside would defeat."""
        self.assertIn('<div class="row-acts"></div>', self.get())

    def test_every_card_below_the_steps_has_its_tile(self):
        html = self.get()
        self.assertRegex(self.part(html, 'gs-search'), r'it-teal')
        self.assertRegex(self.part(html, 'gs-finish'), r'it-amber')
        self.assertLess(html.index('id="gs-next"'), html.index('id="gs-search"'))

    def test_the_old_pages_classes_are_gone(self):
        html = self.get()
        for old in ('gs-card', 'gs-tag', 'gs-pair', 'gs-half', 'gs-done-note', '<ol class="gs-steps'):
            self.assertNotIn(old, html)
        css = _css()
        for old in ('.gs-card', '.gs-steps', '.gs-tag', '.gs-pair', '.gs-half', '.gs-done-note', '.gs-opt-head',
                    '.gs-run-mark', '.gs-run-spin', '.gs-run-time'):
            self.assertNotIn(old, css)


class LayoutRuleTests(unittest.TestCase):
    """The three a browser found (dev/docs/BUGS.md 2026-12-22); jsdom lays nothing out, so
    these hold the rules themselves."""

    def rule(self, selector):
        m = re.search(r'^' + re.escape(selector) + r' \{[^}]*\}', _css(), re.M)
        self.assertIsNotNone(m, f'no rule for {selector}')
        return m.group(0)

    def test_a_button_carrying_an_account_name_wraps(self):
        for selector in ('.band-row.gs-step > .row-acts .btn', '.gs-b-acts .btn'):
            rule = self.rule(selector)
            self.assertIn('white-space: normal;', rule, selector)
            self.assertIn('overflow-wrap: anywhere;', rule, selector)

    def test_a_card_heads_count_stays_on_one_line(self):
        self.assertIn('white-space: nowrap;', self.rule('.card-head .cnt'))

    def test_the_folded_sidebar_hides_only_its_own_counts(self):
        css = _css()
        self.assertIn('body.nav-min .sidebar .nav-count,', css)
        self.assertNotRegex(css, r'body\.nav-min \.nav-count\b')


class FinishedInstallTests(_Case):
    def test_the_finished_steps_fold_to_one_line(self):
        self.finish_setup()
        core = self.part(self.get(), 'gs-steps')
        self.assertIn('All four are done.', core)
        self.assertIn('data-gs-unfold', core)
        self.assertIn('<div id="gs-step-rows" hidden>', core)
        self.assertEqual(len(re.findall(r'<div class="band-row gs-step ', core)), 4,
                         'the folded steps are still there to show')

    def test_unfinished_steps_are_never_folded(self):
        core = self.part(self.get(), 'gs-steps')
        self.assertIn('<div id="gs-step-rows">', core)
        self.assertNotIn('data-gs-unfold', core)

    def test_the_done_notice_is_an_ok_banner(self):
        self.finish_setup()
        html = self.get()
        self.assertIn('<div class="notice-banner notice-banner-ok">', html)
        self.assertIn('ChannelBin is set up', html)


class UnreadableTests(_Case):
    def test_steps_that_cannot_be_read_are_a_warn_banner_with_the_way_to_readiness(self):
        with mock.patch.object(readiness, 'Context', side_effect=AttributeError('running')), \
                self.assertLogs('app.routes.setup', level='WARNING'):
            html = self.t.app.test_client().get('/get-started').get_data(as_text=True)
        banner = html[html.index('<div class="notice-banner notice-banner-warn">'):html.index('id="gs-search"')]
        self.assertIn('href="/readiness"', banner)
        self.assertIn('<p class="page-lede">What a new install still needs.</p>', html)


class ExamplesLoadingTests(_Case):
    def test_the_card_explains_no_button_it_is_not_showing(self):
        make_account(name='Example channels (M3UPT)', is_example=True, channel_count=900)
        db.session.commit()
        self.assertIn('Delete the examples removes', self.part(self.get(), 'gs-examples'))
        with examples._lock:
            examples._loading.update({'account_id': None, 'started_at': datetime.utcnow()})
        card = self.part(self.get(), 'gs-examples')
        self.assertNotIn('Delete the examples', card)
        self.assertNotIn('Keep the examples', card)


if __name__ == '__main__':
    unittest.main()
