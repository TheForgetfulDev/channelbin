"""Tier 0 - the channel page's Add to Guide asks before adding a second row of one stream.

When another row of the channel's stream - the same URL, or the same provider stream on
another account - is already in the guide, Add to Guide opens the "Add a duplicate stream"
question naming the guide row and its account, and posts the form with `confirm` only on Add
anyway. Before, the route redirected with query parameters nothing read, so the click did
nothing and said nothing (dev/docs/BUGS.md 2026-12-05 @ 07:48:23 PM, dev/changelog/1895).

The Count its history switch on a replacement's page moves and posts when it is clicked: the
page's click delegate cancelled every click on a `[data-act]`, the switch's input included, so
the box never changed and its change handler never ran (dev/docs/BUGS.md 2026-12-18 @
05:53:49 PM, dev/changelog/2100).

tests/support/channel_detail_guide_add.mjs runs the shipped util.js and channel-detail.js
against the pages the Flask app really rendered and reports; every assertion lives here.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_channel_detail_guide_add_js
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from app import db  # noqa: E402
from app import channel_successors as successors  # noqa: E402
from app.config import load_config  # noqa: E402
from app.database import AccountSyncLog  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'channel_detail_guide_add.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='channel_guide_add_js_')
    try:
        acc_a = seed.make_account(name='Strong A')
        acc_b = seed.make_account(name='Strong B')
        a = seed.make_channel(acc_a, stream_id=101, name='TSN 2', in_guide=True)
        b = seed.make_channel(acc_b, stream_id=202, name='TSN 2')
        other = seed.make_channel(acc_a, stream_id=303, name='TSN 2')
        a.stream_url = 'http://a.example.test/live/u/p/101'
        # A different provider channel on the guide row's exact address: the one clash left
        # now that a guide row is its provider channel's on every account (dev/changelog/2043).
        b.stream_url = a.stream_url
        other.stream_url = 'http://a.example.test/live/u/p/303'
        # A channel the last sync dropped and the one it found in its place
        # (tests/test_channel_successors_pages.py seeds the same).
        acc_c = seed.make_account(name='Strong C')
        sync_start = datetime.utcnow() - timedelta(hours=1)
        acc_c.last_sync_at = sync_start + timedelta(minutes=5)
        db.session.add(AccountSyncLog(account_id=acc_c.id, started_at=sync_start,
                                      completed_at=acc_c.last_sync_at, status='SUCCESS'))
        old = seed.make_channel(acc_c, stream_id=404, name='ESPN')
        new = seed.make_channel(acc_c, stream_id=505, name='ESPN HD')
        old.provider_stream_id = new.provider_stream_id = '1001'
        old.last_seen_at = sync_start - timedelta(hours=3)
        new.last_seen_at = sync_start + timedelta(minutes=1)
        db.session.commit()
        ids = {'conflict': b.id, 'clean': other.id, 'replaced': new.id}
        successors.accept(old.id, new.id, successors.CARRY_PIECES, cfg=load_config())
        db.session.remove()
        client = t.app.test_client()
        for name, ch_id in ids.items():
            resp = client.get(f'/channels/{ch_id}')
            assert resp.status_code == 200, resp.status_code
            with open(os.path.join(tmp, f'{name}.html'), 'w', encoding='utf-8') as fh:
                fh.write(resp.get_data(as_text=True))
        proc = subprocess.run(['node', HARNESS, tmp, REPO], capture_output=True, text=True,
                              timeout=120)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed: {proc.stderr}')
        _RESULT = json.loads(proc.stdout)
        return _RESULT
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        t.cleanup()


@unittest.skipUnless(shutil.which('node') and os.path.isdir(JSDOM), 'needs node + jsdom')
class ChannelPageGuideAddTests(unittest.TestCase):

    def test_the_page_loads_without_errors(self):
        r = _observe()
        for key in ('conflictAddAnyway', 'clean'):
            self.assertEqual(r[key]['errors'], [], key)

    def test_a_conflict_asks_before_posting_and_names_the_account(self):
        r = _observe()['conflictAddAnyway']
        self.assertGreaterEqual(r['forms'], 1)
        self.assertFalse(r['passedThrough'], 'the post must wait for the answer')
        self.assertIsNotNone(r['dialog'])
        self.assertIn('Add a duplicate stream', r['dialog']['title'])
        self.assertEqual(r['dialog']['items'], ['TSN 2 (Strong A)'])
        self.assertIn('Add anyway', r['dialog']['buttons'])

    def test_add_anyway_posts_with_confirm(self):
        r = _observe()['conflictAddAnyway']
        self.assertEqual(len(r['submitted']), 1, r['submitted'])
        self.assertEqual(r['submitted'][0]['confirm'], '1')
        self.assertIn('/toggle', r['submitted'][0]['action'])

    def test_cancel_posts_nothing(self):
        r = _observe()['conflictCancel']
        self.assertEqual(r['submitted'], [])

    def test_the_history_switch_moves_and_posts_when_clicked(self):
        r = _observe()['historySwitch']
        self.assertTrue(r['found'], 'the replacement page has no history switch')
        self.assertEqual(r['errors'], [])
        self.assertNotEqual(r['afterClick'], r['before'], 'a click must move the switch')
        self.assertEqual(len(r['posted']), 1, r['posted'])

    def test_no_conflict_lets_the_post_through_unasked(self):
        r = _observe()['clean']
        self.assertTrue(r['passedThrough'])
        self.assertIsNone(r['dialog'])


if __name__ == '__main__':
    unittest.main()
