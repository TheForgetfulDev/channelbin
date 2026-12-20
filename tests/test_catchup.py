"""Catch-up: what a provider says about a channel's archive of past programs is read at sync,
stored on the channel row, and shown on the channel page (app/catchup.py, dev/changelog/2121).

Covers:
  - ParseTests: the Xtream catalog's `tv_archive` / `tv_archive_duration` and the playlist's
    `catchup` / `catchup-days` / `timeshift` / `tvg-rec` attributes, each of the three
    answers (has it, has none, said nothing) named.
  - CatalogMatchTests: a playlist entry takes the catalog's answer for the same stream, matched
    the way live classification matches it.
  - XtreamSyncTests: the sync's fetch step hands the catalog's answer to the playlist entries,
    from a dump, with no request.
  - UpsertTests: the row loop writes the answer on insert, changes it when the feed does, clears
    it when the feed stops saying it, and moves nothing when it is unchanged.
  - ChannelPageTests: the channel page's header badge and its stream facts line.

No network, no real ffmpeg - see CLAUDE.md §Testing.
"""
import json
import os
import sys
import tempfile
import shutil
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402
from app import catchup  # noqa: E402
from app.accounts import _upsert_channels  # noqa: E402
from app.database import Channel, M3uAccount  # noqa: E402
from app.xtream_client import FileXtreamClient, _fetch_and_classify_xtream_streams  # noqa: E402
from tests.support import make_test_app, seed  # noqa: E402


class ParseTests(unittest.TestCase):
    def test_catalog_on_with_days(self):
        self.assertEqual(catchup.from_catalog({'tv_archive': 1, 'tv_archive_duration': 7}),
                         (True, 7))

    def test_catalog_values_may_be_strings(self):
        self.assertEqual(catchup.from_catalog({'tv_archive': '1', 'tv_archive_duration': '3'}),
                         (True, 3))

    def test_catalog_on_without_a_usable_length(self):
        self.assertEqual(catchup.from_catalog({'tv_archive': 1, 'tv_archive_duration': 0}),
                         (True, None))
        self.assertEqual(catchup.from_catalog({'tv_archive': 1, 'tv_archive_duration': 'x'}),
                         (True, None))

    def test_catalog_off(self):
        self.assertEqual(catchup.from_catalog({'tv_archive': 0, 'tv_archive_duration': 7}),
                         (False, None))

    def test_catalog_saying_nothing(self):
        self.assertEqual(catchup.from_catalog({'stream_id': 4}), (None, None))
        self.assertEqual(catchup.from_catalog({'tv_archive': None}), (None, None))

    def test_playlist_mode_with_days(self):
        self.assertEqual(catchup.from_playlist({'catchup': 'xc', 'catchup-days': '5'}), (True, 5))

    def test_playlist_mode_without_days(self):
        self.assertEqual(catchup.from_playlist({'catchup': 'default'}), (True, None))

    def test_playlist_mode_that_is_no_archive(self):
        self.assertEqual(catchup.from_playlist({'catchup': 'vod', 'catchup-days': '5'}),
                         (False, None))

    def test_playlist_older_spellings(self):
        self.assertEqual(catchup.from_playlist({'timeshift': '2'}), (True, 2))
        self.assertEqual(catchup.from_playlist({'tvg-rec': '4'}), (True, 4))
        self.assertEqual(catchup.from_playlist({'tvg-rec': '0'}), (False, None))

    def test_playlist_saying_nothing(self):
        self.assertEqual(catchup.from_playlist({'tvg-id': 'a', 'group-title': 'News'}),
                         (None, None))

    def test_stream_prefers_the_catalog(self):
        stream = {'tv_archive': 0, '_attrs': {'catchup': 'xc', 'catchup-days': '5'}}
        self.assertEqual(catchup.of_stream(stream), (False, None))

    def test_stream_falls_back_to_the_playlist(self):
        stream = {'_attrs': {'catchup': 'xc', 'catchup-days': '5'}}
        self.assertEqual(catchup.of_stream(stream), (True, 5))


class CatalogMatchTests(unittest.TestCase):
    def test_matched_by_provider_stream_id(self):
        entries = [{'stream_id': '101', '_id_source': 'url', '_stream_url': 'http://a.test/x'}]
        given = catchup.take_from_catalog(
            entries, [{'stream_id': 101, 'tv_archive': 1, 'tv_archive_duration': 7}])
        self.assertEqual(given, 1)
        self.assertEqual(catchup.of_stream(entries[0]), (True, 7))

    def test_hash_id_matches_only_by_direct_source(self):
        """A synthesized id is never a key (xtream_client._entry_is_live): a hash that
        happens to equal a real stream id must not take that stream's answer."""
        entries = [{'stream_id': '101', '_id_source': 'hash', '_stream_url': 'http://cdn.test/a'}]
        rows = [{'stream_id': 101, 'tv_archive': 1, 'tv_archive_duration': 7},
                {'stream_id': 202, 'tv_archive': 0, 'direct_source': 'http://cdn.test/a'}]
        catchup.take_from_catalog(entries, rows)
        self.assertEqual(catchup.of_stream(entries[0]), (False, None))

    def test_no_catalog_changes_nothing(self):
        entries = [{'stream_id': '1', '_id_source': 'url', '_attrs': {'catchup': 'xc'}}]
        self.assertEqual(catchup.take_from_catalog(entries, None), 0)
        self.assertEqual(catchup.of_stream(entries[0]), (True, None))


M3U_TEXT = """#EXTM3U
#EXTINF:-1 tvg-id="one.test" tvg-name="One" group-title="News",One
http://cdn.test/live/u/p/101.ts
#EXTINF:-1 tvg-id="two.test" tvg-name="Two" group-title="News",Two
http://cdn.test/live/u/p/102.ts
#EXTINF:-1 tvg-id="three.test" tvg-name="Three" group-title="News",Three
http://cdn.test/live/u/p/103.ts
"""


class XtreamSyncTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='catchup-dump-')
        self.addCleanup(shutil.rmtree, self.dir, True)
        with open(os.path.join(self.dir, 'live_streams_m3u.m3u'), 'w') as f:
            f.write(M3U_TEXT)
        with open(os.path.join(self.dir, 'live_streams_json_api.json'), 'w') as f:
            json.dump([{'stream_id': 101, 'tv_archive': 1, 'tv_archive_duration': 7},
                       {'stream_id': 102, 'tv_archive': 0, 'tv_archive_duration': 0},
                       {'stream_id': 103}], f)
        with open(os.path.join(self.dir, 'live_categories.json'), 'w') as f:
            json.dump([], f)

    def test_playlist_entries_take_the_catalog_answer(self):
        client = FileXtreamClient(self.dir, 'http://api.test', 'u', 'p')
        account = SimpleNamespace(id=1, channel_count=3)
        cfg = {'sync': {'live_classify_collapse_threshold_percent': 20}}
        streams, _outcome, _constructed, _note = _fetch_and_classify_xtream_streams(
            account, client, cfg)
        got = {str(s['stream_id']): catchup.of_stream(s) for s in streams}
        self.assertEqual(got, {'101': (True, 7), '102': (False, None), '103': (None, None)})


def _stream(sid, **overrides):
    base = {'stream_id': sid, 'name': f'Ch{sid}',
            '_stream_url': f'http://provider.test/live/u/p/{sid}.ts',
            'category_id': '7', 'category_name': 'Sports', 'epg_channel_id': f'ch{sid}.test'}
    base.update(overrides)
    return base


class UpsertTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.account = M3uAccount(name='Catch-up', m3u_url='http://provider.test/p.m3u8',
                                  status='OK')
        db.session.add(self.account)
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _sync(self, streams):
        _upsert_channels(self.account, streams)
        db.session.commit()
        db.session.expire_all()
        return Channel.query.filter_by(account_id=self.account.id, stream_id=1).first()

    def test_insert_writes_the_answer(self):
        row = self._sync([_stream(1, _attrs={'catchup': 'xc', 'catchup-days': '7'})])
        self.assertIs(row.catchup, True)
        self.assertEqual(row.catchup_days, 7)

    def test_change_is_written(self):
        self._sync([_stream(1, tv_archive=1, tv_archive_duration=7)])
        row = self._sync([_stream(1, tv_archive=1, tv_archive_duration=3)])
        self.assertEqual(row.catchup_days, 3)
        row = self._sync([_stream(1, tv_archive=0)])
        self.assertIs(row.catchup, False)
        self.assertIsNone(row.catchup_days)

    def test_feed_that_stops_saying_clears_it(self):
        self._sync([_stream(1, tv_archive=1, tv_archive_duration=7)])
        row = self._sync([_stream(1)])
        self.assertIsNone(row.catchup)
        self.assertIsNone(row.catchup_days)

    def test_unchanged_answer_moves_no_updated_at(self):
        first = self._sync([_stream(1, tv_archive=1, tv_archive_duration=7)])
        stamp = first.updated_at
        again = self._sync([_stream(1, tv_archive=1, tv_archive_duration=7)])
        self.assertEqual(again.updated_at, stamp)


class ChannelPageTests(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app()
        self.acc = seed.make_account(name='Sports Pack')
        self.ch = seed.make_channel(self.acc, name='FS1 HD')
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _html(self, catchup_value, days):
        self.ch.catchup = catchup_value
        self.ch.catchup_days = days
        db.session.commit()
        resp = self.t.client.get(f'/channels/{self.ch.id}')
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def _head(self, html):
        return html.split('class="ph-chips"', 1)[1].split('</div>', 1)[0]

    def test_badge_and_line_when_it_has_catch_up(self):
        html = self._html(True, 7)
        self.assertIn('Catch-up 7 days', self._head(html))
        self.assertIn('Catch-up: 7 days', html)

    def test_badge_without_a_length(self):
        html = self._html(True, None)
        self.assertIn('Catch-up</span>', self._head(html))
        self.assertIn('Catch-up: yes, length not given', html)

    def test_no_badge_when_it_has_none(self):
        html = self._html(False, None)
        self.assertNotIn('Catch-up', self._head(html))
        self.assertIn('No catch-up', html)

    def test_no_badge_when_the_feed_said_nothing(self):
        html = self._html(None, None)
        self.assertNotIn('Catch-up', self._head(html))
        self.assertIn('Catch-up not stated by the feed', html)


if __name__ == '__main__':
    unittest.main()
