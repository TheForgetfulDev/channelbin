"""The account page's Usage section and its Content card against DESIGN.md §17.3/§17.7
(dev/changelog/1031).

What the page must keep doing:

  * **Usage is an Overview card after Content**, and a person who hid it on the one-page
    layout the tabs replaced finds it hidden on Overview (dev/changelog/2075).
  * **The Usage card is the one component** `/accounts` draws for a one-account install,
    narrowed to this account even when there are others.
  * **Its numbers are the ledger's sums for the window**, and the window is the same
    `?w=` / saved-pref / All time pick the list page uses, under the same pref key. An
    unknown `?w=` is a 400 here too.
  * **Two Recorded times on one page say which is which**: the Content card's is all time,
    the Usage card's follows its window, and each tooltip says so.
  * **The Content card carries the "right now" numbers** from `current_stats()`, the twin
    of the list row's second line, with the health-band bar.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_account_page_usage
"""
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import seed  # noqa: E402
from tests.test_accounts_stats_conformance import _StatsCase  # noqa: E402
from app import account_stats_view, db  # noqa: E402
from app.database import UserPref  # noqa: E402
from app.routes.accounts import OVERVIEW_SECTIONS  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _card(html, section):
    """The markup of one `data-section` card, up to the next section's card (the leading
    space passes over the first paint's `[data-section=...]` rules)."""
    start = html.index(f' data-section="{section}"')
    nxt = html.find(' data-section="', start + 20)
    return html[start:nxt if nxt != -1 else len(html)]


def _srow(html, label):
    m = re.search(r'<div class="srow[^"]*"><span class="sk">' + re.escape(label)
                  + r'</span>(.*?)</div>', html, re.S)
    return m.group(1) if m else ''


def _text(fragment):
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', fragment)).strip()


def _boot(html):
    """The Overview's layout, as the page hands it to Customize this page."""
    return json.loads(re.search(r'<script type="application/json" id="acct-layout-data">(.*?)</script>',
                                html, re.S).group(1))


class SectionTests(_StatsCase):

    def test_usage_is_an_overview_card_after_content(self):
        self.assertEqual(OVERVIEW_SECTIONS, ('stats', 'content', 'usage', 'health', 'provider'))
        acc = seed.make_account(name='Alpha')
        db.session.commit()
        html = self.get(f'/accounts/{acc.id}')
        self.assertEqual(_boot(html)['sections'], list(OVERVIEW_SECTIONS))
        for section in OVERVIEW_SECTIONS:
            self.assertEqual(html.count(f' data-section="{section}"'), 1, section)
        self.assertLess(html.index(' data-section="content"'), html.index(' data-section="usage"'))
        # A card with a head, like its siblings - never a bare block in the arranged list.
        self.assertRegex(_card(html, 'usage'), r'<h2>.*Usage</h2>')

    def test_the_old_pages_hidden_cards_carry_over_to_overview(self):
        """dev/changelog/2075: a person who hid Usage and Details on the one-page layout finds
        Usage and From the provider hidden on Overview, in mockup 100's order; a card that
        moved to its own tab (History here) is not hidden anywhere."""
        acc = seed.make_account(name='Alpha')
        db.session.add(UserPref(key='account_detail_sections', value=json.dumps(
            {'order': ['details', 'history', 'content', 'usage'], 'hidden': ['usage', 'details', 'history']})))
        db.session.commit()
        html = self.get(f'/accounts/{acc.id}')
        boot = _boot(html)
        for device in ('pref', 'pref_phone'):
            self.assertEqual(boot[device], {'order': list(OVERVIEW_SECTIONS), 'hidden': ['usage', 'provider']})
        first = re.search(r'<style id="acct-layout-first">(.*?)</style>', html, re.S).group(1)
        self.assertRegex(first, r'\[data-section="usage"\][^}]*display: none')
        self.assertRegex(first, r'\[data-section="provider"\][^}]*display: none')
        self.assertNotRegex(first, r'\[data-section="content"\][^}]*display: none')
        self.assertNotIn('data-section="history"', html)

    def test_a_layout_of_its_own_wins_over_the_old_one(self):
        acc = seed.make_account(name='Alpha')
        db.session.add(UserPref(key='account_detail_sections', value=json.dumps(
            {'order': ['content', 'usage'], 'hidden': ['usage']})))
        db.session.add(UserPref(key='account_overview_layout', value=json.dumps(
            {'order': ['stats', 'health', 'content', 'usage', 'provider'], 'hidden': []})))
        db.session.commit()
        boot = _boot(self.get(f'/accounts/{acc.id}'))
        self.assertEqual(boot['pref']['hidden'], [])
        # The phone has no layout of its own yet, so it starts on the carried one.
        self.assertEqual(boot['pref_phone']['hidden'], ['usage'])


class WindowTests(_StatsCase):

    def setUp(self):
        super().setUp()
        self.acc = seed.make_account(name='Alpha')
        self.other = seed.make_account(name='Beta')
        self.seed_usage(self.acc, 1, hours=1, passed=3, failed=1)
        self.seed_usage(self.acc, 40, hours=2, passed=5)
        self.seed_usage(self.other, 1, hours=4)

    def usage(self, window=None):
        url = f'/accounts/{self.acc.id}' + (f'?w={window}' if window else '')
        return self.get(url)

    def test_the_usage_numbers_are_the_ledgers_sums_for_the_window(self):
        for window, capture, passed, failed in (('7d', '1h', '3', '1'),
                                                ('30d', '1h', '3', '1'),
                                                ('all', '3h', '8', '1')):
            with self.subTest(window=window):
                card = _card(self.usage(window), 'usage')
                self.assertEqual(_text(_srow(card, 'Recorded time')), capture)
                self.assertEqual(_text(_srow(card, 'Health checks passed')), passed)
                self.assertEqual(_text(_srow(card, 'Health checks failed')), failed)

    def test_the_card_is_this_accounts_only(self):
        """Beta recorded 4h. The account page is narrowed to its own account, so it gets
        the one-account Usage card and none of Beta's time - never the comparison."""
        html = self.usage('all')
        self.assertNotIn('id="acst-table"', html)
        self.assertEqual(_text(_srow(_card(html, 'usage'), 'Recorded time')), '3h')

    def test_the_content_cards_recorded_time_is_all_time_whatever_the_window(self):
        content = _card(self.usage('7d'), 'content')
        self.assertEqual(_text(_srow(content, 'Recorded time')), '3h')
        self.assertEqual(_text(_srow(content, 'Recordings')), '2')

    def test_each_recorded_time_says_which_one_it_is(self):
        # Rendered into an attribute, where the tooltip's `&#10;` line break is escaped.
        all_time = account_stats_view.ALL_TIME_NOTE.replace('&', '&amp;')
        window = account_stats_view.WINDOW_NOTE.replace('&', '&amp;')
        html = self.usage('7d')
        content = _srow(_card(html, 'content'), 'Recorded time')
        usage = _srow(_card(html, 'usage'), 'Recorded time')
        self.assertIn(all_time, content)
        self.assertNotIn(window, content)
        self.assertIn(window, usage)
        self.assertNotIn(all_time, usage)
        self.assertIn(all_time,
                      _srow(_card(html, 'content'), 'Recordings'))

    def test_an_unknown_window_is_a_400(self):
        self.assertEqual(self.client.get(f'/accounts/{self.acc.id}?w=bogus').status_code, 400)

    def test_the_saved_window_is_the_one_the_list_page_saves(self):
        db.session.add(UserPref(key=account_stats_view.WINDOW_PREF_KEY, value=json.dumps('7d')))
        db.session.commit()
        card = _card(self.usage(), 'usage')
        self.assertRegex(card, r'class="chip active"[^>]*data-win="7d"')
        self.assertEqual(_text(_srow(card, 'Recorded time')), '1h')

    def test_the_chips_land_back_on_their_section(self):
        """A chip reloads the page; without the fragment it lands at the top, two cards
        above the Usage card (and on /accounts, a whole list above the stats)."""
        self.assertIn('href="?w=7d&amp;tab=overview#usage-card"', self.usage())
        # On /accounts the chips also keep the page on its Usage tab (dev/changelog/2073).
        self.assertIn('href="?w=7d&amp;tab=usage#acct-stats"', self.get('/accounts'))

    def test_a_missing_account_still_goes_back_to_the_list(self):
        resp = self.client.get('/accounts/9999')
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers['Location'].endswith('/accounts'))


class ContentCardTests(_StatsCase):

    def test_the_content_card_carries_the_current_numbers(self):
        acc = seed.make_account(name='Alpha')
        good = seed.make_channel(acc, name='good')
        bad = seed.make_channel(acc, name='bad')
        good.health_score = 95.0
        bad.health_score = 10.0
        seed.make_channel(acc, name='untested')
        seed.make_group(name='G', members=[good, bad])
        db.session.commit()
        from app.config import load_config
        from app import account_stats
        cur = account_stats.current_stats([acc.id], load_config())[acc.id]
        html = self.get(f'/accounts/{acc.id}')
        content, health = _card(html, 'content'), _card(html, 'health')
        self.assertEqual(_text(_srow(content, 'In your merged channels')), str(cur['in_group']))
        self.assertEqual(_text(_srow(content, 'Recording in merged channels')), str(cur['recording_memberships']))
        self.assertEqual(_text(_srow(content, 'Guide rows it can feed')),
                         f"{cur['guide_rows_fed']} of {cur['guide_rows_total']}")
        # Health has a card of its own on Overview (dev/changelog/2075).
        self.assertEqual(_text(_srow(health, 'Average health score')),
                         str(round(cur['avg_score'])))
        self.assertEqual(_text(_srow(health, 'Failing right now')), str(cur['failing']))
        self.assertGreater(cur['failing'], 0)
        self.assertIn('class="acst-bandbar"', health)
        self.assertIn('Tested channels by health band', health)

    def test_in_a_group_links_to_the_search_and_failing_does_not(self):
        """Failing counts losing streaks as well as the failing band, and no channel-search
        filter finds exactly that set - a link would open a different number."""
        acc = seed.make_account(name='Alpha')
        ch = seed.make_channel(acc, name='bad')
        ch.health_score = 5.0
        seed.make_group(name='G', members=[ch])
        db.session.commit()
        html = self.get(f'/accounts/{acc.id}')
        group_row = _srow(_card(html, 'content'), 'In your merged channels')
        self.assertIn('f.group=__any__', group_row)
        self.assertIn(f'f.acct={acc.id}', group_row)
        self.assertNotIn('<a ', _srow(_card(html, 'health'), 'Failing right now'))

    def test_an_untested_account_says_so_and_zeros_are_faint(self):
        acc = seed.make_account(name='Alpha')
        seed.make_channel(acc, name='untested')
        db.session.commit()
        html = self.get(f'/accounts/{acc.id}')
        content, health = _card(html, 'content'), _card(html, 'health')
        self.assertIn('Not tested yet', health)
        self.assertIn('text-faint">-', _srow(health, 'Average health score'))
        for label in ('In your merged channels', 'Recording in merged channels', 'Failing right now'):
            row = _srow(health if label == 'Failing right now' else content, label)
            self.assertIn('text-faint">0', row, label)
            self.assertNotIn('<a ', row, label)


if __name__ == '__main__':
    unittest.main()
