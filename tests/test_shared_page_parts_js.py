"""Parts that two or three page scripts each wrote for themselves and now ask one home for
(dev/changelog/2313): the cells of a channel collection's table and of an IPTV output
category's (static/js/channel-table.js), a Settings list's band counts
(util.js::syncSettingsBands), and a player's one recovery from a decode error
(util.js::watchDecodeFailure). The copies had drifted: a failed check was red on one page
and plain on the other. These hold that each page asks the shared part and carries no copy.

  python3 -m unittest tests.test_shared_page_parts_js
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


class ChannelTableTests(unittest.TestCase):
    PAGES = (('static/js/channel-collection.js', 'templates/channels/collection.html'),
             ('static/js/iptv-output-category.js', 'templates/iptv_output_category.html'))
    #: Words only the shared cells say. A page script holding one has grown its own cell.
    CELL_WORDS = ('No score.', 'Not measured.', 'Never checked.', 'Same stream, tested once.',
                  'Under the bar.', 'Click to sort by it', 'No channels match.', 'more of')

    def test_the_shared_script_holds_every_cell(self):
        shared = _read('static/js/channel-table.js')
        for words in self.CELL_WORDS:
            self.assertIn(words, shared)

    def test_no_page_script_carries_a_cell_of_its_own(self):
        for script, _template in self.PAGES:
            source = _read(script)
            for words in self.CELL_WORDS:
                self.assertNotIn(words, source, f'{script} draws "{words}" itself')
            self.assertIn('channelTable.', source)

    def test_each_page_loads_the_shared_script_before_its_own(self):
        for script, template in self.PAGES:
            html = _read(template)
            shared = html.index("js/channel-table.js')")
            own = html.index(f"js/{os.path.basename(script)}')")
            self.assertLess(shared, own, template)

    def test_a_failed_check_is_red_and_a_missing_score_is_a_hyphen(self):
        """The two drifts the copies had: decided once, here."""
        shared = _read('static/js/channel-table.js')
        self.assertIn("r.checked_ok ? 'text-muted' : 'text-danger'", shared)
        self.assertNotIn('&mdash;', shared)


class RunningCheckTests(unittest.TestCase):
    """A running check's card and log are drawn by static/js/check-live.js on every page that
    shows them (dev/changelog/2442)."""
    PAGES = (('static/js/group-detail.js', 'templates/channels/group_detail.html'),
             ('static/js/group-detail.js', 'templates/sports_game_check.html'),
             ('static/js/channel-collection.js', 'templates/channels/collection.html'))

    def test_each_page_loads_the_shared_script_first_and_draws_nothing_itself(self):
        for script, template in self.PAGES:
            html, source = _read(template), _read(script)
            self.assertIn("{% include 'channels/_check_live.html' %}", html, template)
            self.assertLess(html.index("js/check-live.js')"), html.index(f"js/{os.path.basename(script)}')"), template)
            self.assertIn('checkLive.draw(', source, script)
            for part in ('gd-hero', 'gd-hs-', 'gd-accs', 'gd-test-log'):
                self.assertNotIn(part, source, f'{script} draws {part} itself')


class SettingsBandsTests(unittest.TestCase):
    PAGES = ('static/js/group-detail.js', 'static/js/channel-detail.js', 'static/js/account-detail.js')

    def test_each_detail_page_counts_its_bands_through_the_shared_helper(self):
        self.assertIn('function syncSettingsBands(root, view, rowsOf, eachBand)', _read('static/js/util.js'))
        for script in self.PAGES:
            source = _read(script)
            self.assertIn('syncSettingsBands(', source, script)
            self.assertNotIn('${basic} of ${all}', source, f'{script} counts a band itself')


class DecodeRecoveryTests(unittest.TestCase):
    PLAYERS = ('static/js/live-preview.js', 'static/js/recording-player.js')

    def test_one_recovery_then_the_failure_lives_in_one_place(self):
        util = _read('static/js/util.js')
        self.assertEqual(len(re.findall(r'\.recoverMediaError\(\)', util)), 1)
        for script in self.PLAYERS:
            source = _read(script)
            self.assertIn('watchDecodeFailure(video,', source, script)
            self.assertNotIn('recoverMediaError', source, f'{script} recovers by itself')


class StatusBadgeClassTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-25: a collection's "In it" badge named `b-ok`, a class no
    stylesheet has, so the one status that is good drew with no color."""

    def test_every_status_badge_class_has_a_rule(self):
        from app import channel_collections_view, output_arrangement_view
        css = _read('static/css/style.css')
        for module in (channel_collections_view, output_arrangement_view):
            for status, words in module.STATUS_WORDS.items():
                self.assertRegex(css, r'\.' + re.escape(words[0]) + r'\b',
                                 f'{module.__name__} {status}: no rule for .{words[0]}')


if __name__ == '__main__':
    unittest.main()
