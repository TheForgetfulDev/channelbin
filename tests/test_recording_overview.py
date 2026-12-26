"""A recording's Overview tab (mockup 102, dev/changelog/2093): its cards in two columns that a
person arranges per device, How it went always there, and four fixes to the page's frame (the
Health number's color, restarts in their own words, a banner's separator that never starts a
line, a header that fits a phone held sideways)."""
import json
import os
import re
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from app import db, recording_page, recording_story
from app.database import (
    REC_STATUS_ABORTED, REC_STATUS_COMPLETED, REC_STATUS_CONVERTING, REC_STATUS_FAILED,
    REC_STATUS_IN_PROGRESS, REC_STATUS_SCHEDULED, RESTART_ATTEMPTED, RecordingEvent, UserPref,
)
from tests.support import seed
from tests.support.app import make_test_app

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSS = os.path.join(REPO, 'static', 'css', 'style.css')


def _rec(status, **kw):
    base = dict(status=status, converted_gap_seconds=None, actual_duration_seconds=None,
                scheduled_duration_seconds=3600, segments=[], reconnect_count=0)
    base.update(kw)
    return SimpleNamespace(**base)


class HowItWentTests(unittest.TestCase):
    """How it went says something in every state, and never reads a failed or cancelled
    recording as a clean one."""

    def test_before_it_runs_it_says_when_it_starts(self):
        lines, trouble = recording_story.how_it_went(_rec(REC_STATUS_SCHEDULED), [],
                                                     starts_at='7:45 PM today')
        self.assertFalse(trouble)
        self.assertTrue(lines[0].startswith('Nothing yet: it starts at 7:45 PM today.'))

    def test_a_clean_finished_run_says_the_whole_window_and_ends_on_the_join(self):
        lines, trouble = recording_story.how_it_went(
            _rec(REC_STATUS_COMPLETED, actual_duration_seconds=3600, segments=[1]), [],
            join='ChannelBin joined its one segment into the file.')
        self.assertFalse(trouble)
        self.assertEqual(lines, ['It recorded the whole window with no stalls: 1h 0m 0s of video.',
                                 'ChannelBin joined its one segment into the file.'])

    def test_a_short_clean_run_never_claims_the_whole_window(self):
        lines, trouble = recording_story.how_it_went(
            _rec(REC_STATUS_COMPLETED, actual_duration_seconds=1800, segments=[1]), [])
        self.assertEqual(lines, ['It recorded 30m 0s of its 1h window, with no stalls.'])
        self.assertTrue(trouble)

    def test_failed_and_cancelled_runs_always_point_at_the_event_log(self):
        for status in (REC_STATUS_FAILED, REC_STATUS_ABORTED):
            lines, trouble = recording_story.how_it_went(_rec(status, segments=[1]), [])
            self.assertTrue(trouble, status)
            self.assertIn('the banner says why', lines[0])
            lines, _ = recording_story.how_it_went(_rec(status), [])
            self.assertIn('captured anything', lines[0], status)

    def test_trouble_is_the_story(self):
        story = ['The stream stopped delivering video 2 times.']
        self.assertEqual(recording_story.how_it_went(_rec(REC_STATUS_IN_PROGRESS), story),
                         (story, True))

    def test_every_status_has_its_own_quiet_line(self):
        from app.database import status_vocabularies
        for status in status_vocabularies()['REC_STATUS'].values():
            lines, _ = recording_story.how_it_went(_rec(status, segments=[1]), [])
            self.assertTrue(lines and 'does not know' not in lines[0], status)

    def test_a_converted_file_missing_video_is_said_with_its_way_out(self):
        lines, trouble = recording_story.how_it_went(
            _rec(REC_STATUS_COMPLETED, actual_duration_seconds=3600, segments=[1],
                 converted_gap_seconds=252), [], gaps_retry=True)
        self.assertTrue(trouble)
        self.assertIn('The converted file is missing 4m 12s of video the recording has. The .ts '
                      'was kept, so Retry conversion can convert it again.', lines)

    def test_a_reconnect_on_a_clean_run_is_said(self):
        lines, _ = recording_story.how_it_went(
            _rec(REC_STATUS_CONVERTING, segments=[1], reconnect_count=2), [])
        self.assertIn('The stream dropped 2 times and ffmpeg got it back without restarting '
                      'the capture. Details has the numbers.', lines)

    def test_the_join_names_what_it_left_out(self):
        self.assertEqual(
            recording_story.join_line(5, 7, {'empty': 1, 'unmeasured': 0, 'discarded': 1}),
            "ChannelBin joined 5 of its 7 segments into the file, leaving out 1 that held no "
            "data and 1 that was the provider's placeholder.")
        self.assertEqual(recording_story.join_line(3, 3, {}),
                         'ChannelBin joined its 3 segments into the file.')
        self.assertEqual(recording_story.join_line(0, 2, {}), '')


class _Page(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        self.now = datetime.utcnow().replace(microsecond=0)
        acct = seed.make_account(name='Northwind')
        self.ch = seed.make_channel(acct, name='Northwind One')
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _finished(self, **kw):
        stop = self.now - timedelta(minutes=10)
        start = stop - timedelta(hours=1)
        kw.setdefault('recorded_duration_seconds', 3600)
        rec = seed.make_recording(status=REC_STATUS_COMPLETED, name='The Match',
                                  channel_id=self.ch.id, start_time=start, stop_time=stop,
                                  started_at=start, **kw)
        seed.make_segment(rec, self.ch, start, stop)
        db.session.commit()
        return rec

    def _page(self, rec):
        return self.t.client.get(f'/recordings/{rec.id}').get_data(as_text=True)

    def _pref(self, key, value):
        db.session.add(UserPref(key=key, value=json.dumps(value)))
        db.session.commit()


def _column(html, col):
    part = html.split(f'data-layout-col="{col}"', 1)[1].split('data-layout-col=', 1)[0]
    return re.findall(r'data-section="(\w+)"', part)


class OverviewLayoutTests(_Page):
    """Overview's cards sit in two columns a person arranges, a desktop and a phone each their
    own; until they do, what they hid on the old page stays hidden."""

    def test_the_cards_start_in_their_columns(self):
        html = self._page(self._finished())
        self.assertEqual(_column(html, 'main'), ['run', 'story'])
        self.assertEqual(_column(html, 'side'), ['picture', 'details'])

    def test_a_card_moved_across_is_drawn_where_it_stays(self):
        self._pref(recording_page.OVERVIEW_LAYOUT_PREF,
                   {'order': list(recording_page.OVERVIEW_SECTIONS), 'hidden': [],
                    'cols': {'details': 'main'}})
        html = self._page(self._finished())
        self.assertIn('details', _column(html, 'main'))
        self.assertNotIn('details', _column(html, 'side'))

    def test_what_the_old_desktop_page_hid_stays_hidden(self):
        """The old desktop Details card held the picture, the run timeline and the numbers."""
        self._pref('recording_detail_sections_desktop',
                   {'order': ['details', 'program', 'segs', 'log'], 'hidden': ['details']})
        lay = recording_page.overview_layout()
        self.assertEqual(lay['desk']['hidden'], ['picture', 'run', 'details'])
        self.assertEqual(lay['phone']['hidden'], [])
        html = self._page(self._finished())
        first = html.split('id="rec-layout-first"', 1)[1].split('</style>', 1)[0]
        self.assertIn('[data-section="run"] { order: 2; display: none; }', first)

    def test_what_the_old_phone_page_hid_stays_hidden_on_a_phone(self):
        self._pref('recording_detail_sections_mobile',
                   {'order': ['shot', 'tl', 'stats', 'program'], 'hidden': ['shot', 'stats']})
        lay = recording_page.overview_layout()
        self.assertEqual(lay['phone']['hidden'], ['picture', 'details'])
        self.assertEqual(lay['desk']['hidden'], [])

    def test_a_layout_of_its_own_wins_over_the_old_one(self):
        self._pref('recording_detail_sections_desktop', {'order': ['details'], 'hidden': ['details']})
        self._pref(recording_page.OVERVIEW_LAYOUT_PREF,
                   {'order': list(recording_page.OVERVIEW_SECTIONS), 'hidden': ['story']})
        self.assertEqual(recording_page.overview_layout()['desk']['hidden'], ['story'])

    def test_customize_uses_the_shared_layout(self):
        html = self._page(self._finished())
        self.assertIn('initSectionLayout({', html)
        self.assertNotIn('Customize sections', html)
        self.assertIn('id="rec-layout-data"', html)


class RunTimelineKeyTests(_Page):

    def test_the_key_names_only_the_marks_drawn_in_words_that_cover_them(self):
        """A recording's final failure is a red mark like a failed restart: the key says
        "Failed", never "Restart failed", and names no kind of mark the bar does not have."""
        from app.database import RECORDING_FAILED
        rec = self._finished()
        db.session.add(RecordingEvent(recording_id=rec.id, event_type=RECORDING_FAILED,
                                      timestamp=rec.start_time + timedelta(minutes=30)))
        db.session.commit()
        key = self._page(rec).split('class="run-tl-key"', 1)[1].split('</div>', 1)[0]
        self.assertIn('<i class="k-dot d-fail"></i>Failed', key)
        self.assertNotIn('Restart failed', key)
        self.assertNotIn('d-paused', key)


class HowItWentCardTests(_Page):

    def test_a_scheduled_recording_has_how_it_went_and_no_run_timeline(self):
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, channel_id=self.ch.id,
                                  start_time=self.now + timedelta(hours=2),
                                  stop_time=self.now + timedelta(hours=3))
        db.session.commit()
        html = self._page(rec)
        self.assertIn('id="rec-story"', html)
        self.assertIn('Nothing yet: it starts at', html)
        self.assertNotIn('id="rec-run"', html)

    def test_a_page_left_on_a_scheduled_recording_reloads_when_it_starts(self):
        """A scheduled page has no run timeline card for the swap to fill."""
        html = self._page(self._finished())
        self.assertIn('initialStatus !== REC.SCHEDULED', html)


class FrameFindingsTests(_Page):
    """The page's frame (dev/changelog/2092): four things it got wrong (dev/changelog/2093)."""

    def _tile(self, html, label):
        tiles = re.findall(r'<div class="mtile[^"]*"[^>]*>.*?</div></div>', html.split('id="rec-tiles"', 1)[1])
        return next(t for t in tiles if f'<div class="m-k">{label}</div>' in t)

    def test_the_health_number_takes_its_bands_color(self):
        rec = self._finished(health_quality_score=5)
        tile = self._tile(self._page(rec), 'Health')
        self.assertIn('<span class="hb-poor hb-text">5</span>', tile)

    def test_a_scheduled_recording_shows_its_channels_health(self):
        self.ch.health_score = 92.4
        rec = seed.make_recording(status=REC_STATUS_SCHEDULED, channel_id=self.ch.id,
                                  start_time=self.now + timedelta(hours=2),
                                  stop_time=self.now + timedelta(hours=3))
        db.session.commit()
        tile = self._tile(self._page(rec), 'Health')
        self.assertIn('<span class="hb-great hb-text">92</span>', tile)
        self.assertIn('the channel it starts on', tile)

    def test_restarts_are_said_apart_from_the_stall_count(self):
        """A restart after a launch that failed is no stall: "1 restart got the stream back"
        under "Stalls 0" read as a contradiction."""
        rec = self._finished(total_stall_count=0, total_restart_count=1)
        db.session.add(RecordingEvent(recording_id=rec.id, event_type=RESTART_ATTEMPTED,
                                      timestamp=rec.start_time + timedelta(minutes=1)))
        db.session.commit()
        tile = self._tile(self._page(rec), 'Stalls')
        self.assertIn('Restarts: 1 tried, 1 worked', tile)
        self.assertNotIn('got the stream back', tile)

    def test_a_banners_separator_never_starts_a_line(self):
        css = open(CSS).read()
        # Nor ends one (dev/changelog/2356): the dot is the next part's, cut off where that
        # part starts a line. tests/test_layout_slips.py holds the rule.
        self.assertIn('clip-path: inset(-4px -4px -4px var(--dot-w))', css)
        self.assertNotIn('.banner-parts > span + span::before', css)
        self.assertNotIn('.banner-parts > span:not(:last-child)::after', css)

    def test_a_detail_header_held_sideways_is_one_row(self):
        css = open(CSS).read()
        block = css.split('@media (max-width: 960px) and (max-height: 500px) {\n  .page-actbar', 1)[1].split('\n}', 1)[0]
        for rule in ('.page-head.ph-detail { flex-wrap: nowrap;',
                     '.page-head.ph-detail .ph-chips { flex-wrap: nowrap; overflow-x: auto;',
                     '.detail-tiles .mtile > .icon-tile, .detail-tiles .mtile .m-s { display: none; }'):
            self.assertIn(rule, block)


if __name__ == '__main__':
    unittest.main()
