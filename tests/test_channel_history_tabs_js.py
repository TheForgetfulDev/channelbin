"""Tier 0 - a channel page's History lists show more and sort on the server, each changing only
its own place in the address, and Accounts that carry it sorts in place (dev/changelog/2103).

Activity, Test history and Recordings that scored it each show 25 at first with Show 25 more,
and Test history and Recordings sort by their headings on the server, so a sort covers every
row and not only the ones shown. Each link swaps only its card, and changes only that list's
parameters in the address: the live refresh swaps the cards from the address, so a link that
put back another list's old parameters would undo that list on the next refresh.

tests/support/channel_history_tabs.mjs runs the shipped util.js, sort-menu.js and
channel-detail.js against the page the Flask app really rendered and reports; every assertion
lives here.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_channel_history_tabs_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db, duplicate_streams  # noqa: E402
from app.database import ChannelEvent, CHANNEL_ADDED_TO_GUIDE  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'channel_history_tabs.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='channel_history_tabs_js_')
    try:
        acc = seed.make_account(name='Sports Pack')
        ch = seed.make_channel(acc, stream_id=1, name='FS1')
        other = seed.make_account(name='Another Pack')
        copy = seed.make_channel(other, stream_id=2, name='FS1 HD')
        for c in (ch, copy):
            c.stream_url = c.raw_stream_url = 'http://streams.example/live/u/p/501.ts'
        ch.health_score, copy.health_score = 90, 40
        db.session.commit()
        duplicate_streams.recompute_and_commit()
        base = datetime.utcnow() - timedelta(days=1)
        for i in range(30):
            seed.make_channel_test(ch, status='COMPLETED', bitrate_kbps=4000 + i,
                                   test_started_at=base + timedelta(minutes=i),
                                   test_ended_at=base + timedelta(minutes=i, seconds=30))
            db.session.add(ChannelEvent(channel_id=ch.id, event_type=CHANNEL_ADDED_TO_GUIDE,
                                        detail=f'event {i}'))
        db.session.commit()
        html = t.app.test_client().get(f'/channels/{ch.id}').get_data(as_text=True)
        # The harness serves the page at /channels/1, whatever id the seed gave it.
        with open(os.path.join(tmp, 'page.html'), 'w', encoding='utf-8') as f:
            f.write(html.replace(f'/channels/{ch.id}?', '/channels/1?')
                    .replace(f'/channels/{ch.id}"', '/channels/1"'))
        out = subprocess.run(['node', HARNESS, tmp, REPO], capture_output=True, text=True, timeout=120)
        if out.returncode != 0:
            raise RuntimeError(f'harness failed: {out.stderr}')
        _RESULT = json.loads(out.stdout)
        return _RESULT
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        t.cleanup()


def _args(address):
    return {k: v[0] for k, v in parse_qs(urlsplit(address).query).items()}


@unittest.skipUnless(shutil.which('node') and os.path.isdir(JSDOM), 'needs node and jsdom')
class HistoryListsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = _observe()

    def test_no_script_errors(self):
        for name, scenario in self.r.items():
            self.assertEqual(scenario.get('errors'), [], name)

    def test_show_more_keeps_a_list_that_moved_after_the_page_was_drawn(self):
        s = self.r['moreKeepsTheOthers']
        self.assertNotIn('tsort', s['drawnWith'], 'the link was drawn before Test history moved')
        self.assertEqual(len(s['asked']), 1)
        want = {'tab': 'history', 'tsort': 'fps', 'tdir': 'asc', 'shown': '50'}
        self.assertEqual(_args(s['asked'][0]), want)
        self.assertEqual(_args(s['address']), want)

    def test_a_chip_starts_its_list_again_and_keeps_the_others(self):
        s = self.r['chipKeepsTheOthers']
        self.assertEqual(_args(s['address']),
                         {'tab': 'history', 'hist': 'tests', 'tests_shown': '50', 'rsort': 'name'})

    def test_a_heading_asks_the_server_for_its_order(self):
        s = self.r['headingSorts']
        self.assertEqual(_args(s['address']), {'tab': 'history', 'tsort': 'bitrate', 'tdir': 'desc'})
        self.assertEqual(s['asked'], [s['address']])

    def test_the_sort_button_asks_the_server_and_works_again_after_the_swap(self):
        s = self.r['sortButton']
        self.assertEqual(s['words'], 'Tested, newest first')
        self.assertEqual(s['keys'], ['tested', 'status', 'fps', 'frames', 'bitrate', 'drops',
                                     'duration', 'score', 'lifetime'])
        self.assertEqual(_args(s['address']),
                         {'tab': 'history', 'recs_shown': '50', 'tsort': 'drops', 'tdir': 'desc'})
        self.assertTrue(s['reboundAfterSwap'])

    def test_the_carriers_sort_in_place_by_account_to_start(self):
        s = self.r['carriers']
        self.assertEqual(s['first'], ['another pack', 'sports pack'])
        self.assertEqual(s['byScore'], ['sports pack', 'another pack'])
        self.assertEqual(s['arrow'], 'descending')
        self.assertEqual(s['asked'], [])


if __name__ == '__main__':
    unittest.main()
