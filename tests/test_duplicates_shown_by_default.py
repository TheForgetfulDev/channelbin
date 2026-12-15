"""A copy of a duplicated stream is never a channel the search cannot find
(dev/changelog/1458, 2030, 2039).

A row of a Channels search is a provider channel, found under any name one of its rows has,
and a showing on the Programs search is its provider channel's: one row however many
accounts carry the stream. "Show duplicates" is no option on either.

  - DefaultTests: a bare Channels search lists the stream once and finds it under the copy's
    name; a bare Programs search lists a stream's showing once and finds it the same way.
  - StoredSearchTests: a search that names its own standing set still parses - an old link
    naming the key, and a rule stored with the key written out (dev/changelog/1394).

No network, no ffmpeg.
"""
import os
import sys
import unittest
from datetime import datetime
from urllib.parse import urlencode

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from werkzeug.datastructures import MultiDict  # noqa: E402

from app import db, duplicate_streams  # noqa: E402
from app.auto_rules import clean_search  # noqa: E402
from app.channel_search import (DEFAULT_STANDING, GRAIN_AIRINGS, GRAIN_CHANNELS,  # noqa: E402
                                SearchContext, SearchState, default_standing_for, search,
                                standing_options_for)
from tests.support import make_test_app, seed  # noqa: E402
from tests.support.search import only_hiding  # noqa: E402

OLD_DEFAULT = only_hiding('showhidden', 'shownotnorm')


class _Case(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        acct = seed.make_account(name='Alpha', last_sync_at=datetime.utcnow())
        self.kept = seed.make_channel(acct, name='FS1 HD', in_guide=True,
                                      last_seen_at=datetime.utcnow())
        self.copy = seed.make_channel(acct, name='Fox Sports 1', last_seen_at=datetime.utcnow())
        self.copy.stream_url = self.copy.raw_stream_url = self.kept.stream_url
        self.other = seed.make_channel(acct, name='Elsewhere', last_seen_at=datetime.utcnow())
        db.session.commit()
        duplicate_streams.recompute()
        db.session.commit()
        db.session.expire_all()
        # One guide per provider channel: the two rows of the one stream share it.
        for ch in (self.kept, self.other):
            seed.make_epg_entry(ch, title=f'Show on {ch.name}', offset_minutes=30)
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _names(self, **kw):
        kw.setdefault('facets', ())
        result = search(SearchState(**kw), SearchContext.build())
        if kw.get('grain') == GRAIN_AIRINGS:
            return sorted(r.title for r in result.rows), result
        return sorted(r.name for r in result.rows), result


class DefaultTests(_Case):

    def test_the_option_is_on_neither_grain(self):
        self.assertNotIn('showdup', DEFAULT_STANDING)
        for grain in (GRAIN_CHANNELS, GRAIN_AIRINGS):
            self.assertNotIn('showdup', {o.key for o in standing_options_for(grain)})
            self.assertNotIn('showdup', default_standing_for(grain))

    def test_a_bare_channel_search_lists_the_stream_once(self):
        names, result = self._names()
        self.assertEqual(names, ['Elsewhere', 'FS1 HD'])
        self.assertEqual(result.standing_hidden, {})

    def test_a_bare_program_search_lists_a_streams_showing_once(self):
        titles, result = self._names(grain=GRAIN_AIRINGS,
                                     standing=default_standing_for(GRAIN_AIRINGS))
        self.assertEqual(titles, ['Show on Elsewhere', 'Show on FS1 HD'])
        self.assertNotIn('showdup', result.standing_hidden)

    def test_the_api_finds_the_channel_under_the_copys_name_and_says_so(self):
        payload = self.t.client.get('/api/channels/search?q=fox').get_json()
        self.assertEqual([r['name'] for r in payload['rows']], ['FS1 HD'],
                         'the channel is findable by the name its other row has')
        self.assertEqual(payload['rows'][0]['stream']['matched_as']['name'], 'Fox Sports 1')

    def test_the_api_finds_a_showing_under_the_copys_name_and_says_so(self):
        payload = self.t.client.get('/api/channels/search?grain=airings&q=fox&in=name').get_json()
        self.assertEqual([r['title'] for r in payload['rows']], ['Show on FS1 HD'])
        channel = payload['rows'][0]['channel']
        self.assertEqual(channel['name'], 'FS1 HD')
        self.assertEqual(channel['stream']['matched_as']['name'], 'Fox Sports 1')


class StoredSearchTests(_Case):

    def test_an_old_link_still_opens_whichever_way_it_spelled_the_option(self):
        """The key is not an option any more. A link that names it, or that was saved with
        it unticked, is answered and lists the same rows, on either grain."""
        for standing in (OLD_DEFAULT, OLD_DEFAULT | {'showdup'}):
            query = urlencode([('standing', k) for k in sorted(standing)])
            resp = self.t.client.get(f'/api/channels/search?{query}')
            self.assertEqual(resp.status_code, 200)
            payload = resp.get_json()
            self.assertEqual(sorted(r['name'] for r in payload['rows']), ['Elsewhere', 'FS1 HD'])
            self.assertNotIn('showdup', payload['standing_hidden'])
            self.assertNotIn('showdup', payload['query_string'])
        resp = self.t.client.get('/api/channels/search?grain=airings&standing=showdup'
                                 '&standing=shownoepg&standing=showuntested')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(sorted(r['title'] for r in resp.get_json()['rows']),
                         ['Show on Elsewhere', 'Show on FS1 HD'])

    def test_a_rule_stored_with_the_key_parses_and_is_written_back_without_it(self):
        """A rule's spelling always writes its standing set, so every rule saved while the
        option existed names it or leaves it out. Both parse to the same search, and what a
        save writes now never names it."""
        base = ('q=show&in=epg-title&standing=grpdedup&standing=shownoepg'
                '&standing=showuntested&grain=airings')
        with_key = base.replace('standing=shownoepg', 'standing=showdup&standing=shownoepg')
        plain, plain_params = clean_search(base)
        named, named_params = clean_search(with_key)
        self.assertEqual(named.standing, plain.standing)
        self.assertEqual(named_params, plain_params)
        self.assertNotIn('showdup', named_params)
        again = SearchState.from_params(MultiDict(
            [tuple(pair.split('=', 1)) for pair in named_params.split('&')]))
        titles = sorted(r.title for r in search(again, SearchContext.build()).rows)
        self.assertEqual(titles, ['Show on Elsewhere', 'Show on FS1 HD'])


if __name__ == '__main__':
    unittest.main()
