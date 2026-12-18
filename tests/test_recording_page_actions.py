"""A recording's page offers one list of buttons per state (app/recording_page.py,
dev/changelog/2085), read by the header and by an upright phone's bar alike, and the line under
its title names the window in the display timezone."""
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app import recording_page as rp
from app.database import (
    REC_STATUS_ABORTED, REC_STATUS_ANALYZING, REC_STATUS_COMPLETED, REC_STATUS_CONCATENATING,
    REC_STATUS_CONVERTING, REC_STATUS_FAILED, REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED,
    REC_STATUS_RETRYING, REC_STATUS_SCHEDULED, RECORDING_PAUSED, RECORDING_RESUMED,
)


def _rec(status, group=False, output_path=None, **kw):
    return SimpleNamespace(status=status, group_id=7 if group else None, output_path=output_path, **kw)


def _acts(status, play=False, download=False, recover_act=None, gaps_retry=False,
          ts=False, segs=False, **kw):
    return rp.page_actions(_rec(status, **kw), play=play, download=download,
                           recover_act=recover_act, gaps_retry=gaps_retry,
                           ts_source_available=ts, segment_files_on_disk=segs)


class StateButtonTests(unittest.TestCase):

    def test_capturing_stops_first_and_pauses_from_the_menu(self):
        a = _acts(REC_STATUS_IN_PROGRESS, play=True, group=True)
        self.assertEqual((a['main'], a['side']), ('stop', ['play', 'extend']))
        self.assertEqual(a['menu'], ['pause', 'switch', 'block', 'find', 'url', 'logs', rp.SEP, 'abort'])

    def test_only_a_group_recording_offers_switch(self):
        self.assertNotIn('switch', _acts(REC_STATUS_IN_PROGRESS)['menu'])

    def test_a_paused_recording_resumes_and_never_offers_switch(self):
        """The server refuses a switch while paused (switch_recording_channel), so the page
        never offers one there, group or not."""
        a = _acts(REC_STATUS_PAUSED, play=True, group=True)
        self.assertEqual((a['main'], a['side']), ('resume', ['stop', 'extend', 'play']))
        self.assertNotIn('switch', a['menu'])
        self.assertEqual(a['bar'], ['resume', 'stop', 'extend'])
        self.assertEqual(a['bar_menu'][:2], ['play', rp.SEP], 'the fourth button leads the bar menu')

    def test_retrying_stops(self):
        a = _acts(REC_STATUS_RETRYING, play=True)
        self.assertEqual(a['bar'], ['stop', 'play'])
        self.assertEqual(a['menu'][-2:], [rp.SEP, 'abort'])

    def test_scheduled_edits_and_cancels_last(self):
        a = _acts(REC_STATUS_SCHEDULED)
        self.assertEqual(a['main'], 'edit')
        self.assertEqual(a['menu'], ['find', 'url', 'logs', rp.SEP, 'cancel'])

    def test_a_join_has_no_button_to_stop_it(self):
        a = _acts(REC_STATUS_CONCATENATING)
        self.assertIsNone(a['main'])
        self.assertEqual(a['bar'], [])
        self.assertEqual(a['bar_menu'], ['retry-concat', 'url', 'logs'])

    def test_processing_and_converting_cancel(self):
        self.assertEqual(_acts(REC_STATUS_ANALYZING)['main'], 'cancel-analysis')
        a = _acts(REC_STATUS_CONVERTING, ts=True)
        self.assertEqual(a['main'], 'cancel-convert')
        self.assertIn('retry-convert', a['menu'])
        self.assertNotIn('retry-convert', _acts(REC_STATUS_CONVERTING)['menu'])

    def test_a_failure_with_something_to_recover_promotes_recovery(self):
        a = _acts(REC_STATUS_FAILED, recover_act='retry-convert', ts=True, play=True,
                  output_path='/x.ts', download=True)
        self.assertEqual((a['main'], a['side']), ('retry-convert', ['play']))
        self.assertEqual(a['menu'], ['again', 'path', 'download', 'url', 'logs', rp.SEP, 'delete'])

    def test_a_failure_with_nothing_on_disk_records_again(self):
        a = _acts(REC_STATUS_FAILED)
        self.assertEqual(a['main'], 'again')
        self.assertNotIn('again', a['menu'])
        self.assertIn('retry-concat', a['menu'])

    def test_a_finished_file_plays_then_downloads(self):
        a = _acts(REC_STATUS_COMPLETED, play=True, download=True, output_path='/x.mp4')
        self.assertEqual(a['bar'], ['play', 'download'])
        self.assertEqual(a['menu'], ['again', 'path', 'url', 'logs', rp.SEP, 'delete'])

    def test_a_kept_source_is_promoted_over_play(self):
        a = _acts(REC_STATUS_COMPLETED, play=True, download=True, gaps_retry=True, ts=True)
        self.assertEqual(a['bar'], ['retry-convert-gaps', 'play'])
        self.assertIn('download', a['menu'])
        self.assertNotIn('retry-convert', a['menu'], 'the promoted retry is not offered twice')

    def test_a_cancelled_recording_with_nothing_left_records_again(self):
        a = _acts(REC_STATUS_ABORTED)
        self.assertEqual(a['main'], 'again')
        self.assertNotIn('again', a['menu'])
        self.assertEqual(a['menu'][-1], 'delete')

    def test_delete_and_abort_are_never_buttons(self):
        for status in (REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
                       REC_STATUS_SCHEDULED, REC_STATUS_FAILED, REC_STATUS_COMPLETED,
                       REC_STATUS_ABORTED):
            a = _acts(status, play=True, download=True)
            for k in ('delete', 'abort', 'cancel'):
                self.assertNotIn(k, a['bar'], status)
                self.assertNotEqual(a['main'], k, status)

    def test_an_unknown_status_gets_the_log_lines_only(self):
        a = _acts('SOMETHING_NEW')
        self.assertEqual((a['main'], a['bar'], a['menu']), (None, [], ['logs']))


class PausedAtTests(unittest.TestCase):

    def test_from_the_start_to_the_last_pause(self):
        start = datetime(2026, 12, 18, 20, 0)
        ev = lambda t, m: SimpleNamespace(event_type=t, timestamp=start + timedelta(minutes=m))  # noqa: E731
        rec = SimpleNamespace(started_at=start, start_time=start,
                              events=[ev(RECORDING_PAUSED, 10), ev(RECORDING_RESUMED, 12),
                                      ev(RECORDING_PAUSED, 40)])
        self.assertEqual(rp.paused_at_seconds(rec), 40 * 60)

    def test_none_without_a_pause(self):
        rec = SimpleNamespace(started_at=None, start_time=datetime(2026, 12, 18), events=[])
        self.assertIsNone(rp.paused_at_seconds(rec))


class WindowLineTests(unittest.TestCase):
    TZ = ZoneInfo('America/New_York')
    NOW = datetime(2026, 12, 18, 17, 0)  # 12:00 PM in New York

    def _rec(self, start, stop, ps=None, pe=None):
        return SimpleNamespace(scheduled_start_time=start, scheduled_stop_time=stop,
                               start_time=start, stop_time=stop,
                               program_start_time=ps, program_stop_time=pe)

    def test_the_program_is_named_when_the_window_pads_it(self):
        rec = self._rec(datetime(2026, 12, 19, 0, 45), datetime(2026, 12, 19, 3, 45),
                        datetime(2026, 12, 19, 1, 0), datetime(2026, 12, 19, 3, 30))
        self.assertEqual(rp.window_line(rec, self.NOW, self.TZ, False),
                         'Today, 7:45 PM to 10:45 PM (the program 8:00 PM to 10:30 PM)')

    def test_a_window_that_is_the_program_says_it_once(self):
        rec = self._rec(datetime(2026, 12, 19, 1, 0), datetime(2026, 12, 19, 3, 30),
                        datetime(2026, 12, 19, 1, 0), datetime(2026, 12, 19, 3, 30))
        self.assertEqual(rp.window_line(rec, self.NOW, self.TZ, False), 'Today, 8:00 PM to 10:30 PM')

    def test_a_stop_on_another_day_names_its_day(self):
        rec = self._rec(datetime(2026, 12, 19, 4, 0), datetime(2026, 12, 19, 6, 0))
        self.assertEqual(rp.window_line(rec, self.NOW, self.TZ, True),
                         'Today, 23:00 to Tomorrow, 01:00')



class PageTooltipTests(unittest.TestCase):
    """A button's tooltip keeps its line breaks as markup: an escaped one shows "&#10;" as text
    (dev/changelog/2092)."""

    def setUp(self):
        from tests.support import make_test_app
        self.t = make_test_app()

    def tearDown(self):
        self.t.cleanup()

    def test_the_stop_buttons_tip_breaks_its_lines(self):
        from app.database import db
        from tests.support import seed
        rec = seed.make_recording(status=REC_STATUS_IN_PROGRESS, name='Live')
        db.session.commit()
        html = self.t.client.get(f'/recordings/{rec.id}').get_data(as_text=True)
        self.assertIn('data-tip="End the recording now, for good.&#10;Capture stops', html)
        self.assertNotIn('&amp;#10;', html)


if __name__ == '__main__':
    unittest.main()
