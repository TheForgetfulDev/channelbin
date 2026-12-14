"""A copy of a duplicated stream is never a channel the search cannot find
(dev/changelog/1458, 2030).

"Show duplicates" was off by default, so every copy of a duplicated stream but the kept one
was left out of a bare search - and the person looking for one of those channels was told,
in effect, that it did not exist. On Programs the option is on by default. On Channels there
is no option: a row is a provider channel, found under any name one of its rows has.

  - DefaultTests: a bare Channels search lists the stream once and finds it under the copy's
    name; a bare Programs search lists every copy's showings, and unticking folds them.
  - StoredSearchTests: a search that names its own standing set still parses - an old
    Channels link naming the key, and a rule stored with the old defaults written out
    (dev/changelog/1394).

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
                                standing_applied, standing_options_for)
from tests.support import make_test_app, seed  # noqa: E402
from tests.support.search import only_hiding  # noqa: E402

OLD_DEFAULT = only_hiding('showhidden', 'showdup', 'shownotnorm')


class _Case(unittest.TestCase):

    def setUp(self):
        self.t = make_test_app()
        acct = seed.make_account(name='Alpha', last_sync_at=datetime.utcnow())
        self.kept = seed.make_channel(acct, name='FS1 HD', in_guide=True,
                                      last_seen_at=datetime.utcnow())
        self.copy = seed.make_channel(acct, name='Fox Sports 1', last_seen_at=datetime.utcnow())
        self.copy.stream_url = self.copy.raw_stream_url = self.kept.stream_url
        self.other = seed.make_channel(acct, name='Elsewhere', last_seen_at=datetime.utcnow())
        for ch in (self.kept, self.copy, self.other):
            seed.make_epg_entry(ch, title=f'Show on {ch.name}', offset_minutes=30)
        db.session.commit()
        duplicate_streams.recompute()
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

    def test_the_option_is_on_by_default_on_programs_and_absent_on_channels(self):
        self.assertNotIn('showdup', DEFAULT_STANDING)
        self.assertNotIn('showdup', {o.key for o in standing_options_for(GRAIN_CHANNELS)})
        self.assertFalse(standing_applied(default_standing_for(GRAIN_AIRINGS), 'showdup'))

    def test_a_bare_channel_search_lists_the_stream_once(self):
        names, result = self._names()
        self.assertEqual(names, ['Elsewhere', 'FS1 HD'])
        self.assertEqual(result.standing_hidden, {})

    def test_a_bare_program_search_lists_every_copys_showings(self):
        titles, _result = self._names(grain=GRAIN_AIRINGS,
                                      standing=default_standing_for(GRAIN_AIRINGS))
        self.assertEqual(titles, ['Show on Elsewhere', 'Show on FS1 HD', 'Show on Fox Sports 1'])

    def test_the_api_finds_the_channel_under_the_copys_name_and_says_so(self):
        payload = self.t.client.get('/api/channels/search?q=fox').get_json()
        self.assertEqual([r['name'] for r in payload['rows']], ['FS1 HD'],
                         'the channel is findable by the name its other row has')
        self.assertEqual(payload['rows'][0]['stream']['matched_as']['name'], 'Fox Sports 1')

    def test_unticking_it_on_programs_folds_them_again_and_says_how_many(self):
        titles, result = self._names(grain=GRAIN_AIRINGS,
                                     standing=default_standing_for(GRAIN_AIRINGS) - {'showdup'})
        self.assertEqual(titles, ['Show on Elsewhere', 'Show on FS1 HD'])
        self.assertEqual(result.standing_hidden['showdup'], 1)


class StoredSearchTests(_Case):

    def test_an_old_channels_link_still_opens_whichever_way_it_spelled_the_option(self):
        """The key is not an option on this grain any more. A link that names it, or that
        was saved with it unticked, is answered and lists the same rows."""
        for standing in (OLD_DEFAULT, OLD_DEFAULT | {'showdup'}):
            query = urlencode([('standing', k) for k in sorted(standing)])
            resp = self.t.client.get(f'/api/channels/search?{query}')
            self.assertEqual(resp.status_code, 200)
            payload = resp.get_json()
            self.assertEqual(sorted(r['name'] for r in payload['rows']), ['Elsewhere', 'FS1 HD'])
            self.assertNotIn('showdup', payload['standing_hidden'])

    def test_a_rule_stored_with_the_old_defaults_keeps_hiding_duplicates(self):
        """A rule's spelling always writes its standing set, so the day the default moved
        is not the day the rule starts matching both copies."""
        stored = urlencode(SearchState(
            grain=GRAIN_AIRINGS, q='show',
            standing=default_standing_for(GRAIN_AIRINGS) - {'showdup'}).to_params(explicit=True))
        state, params = clean_search(stored)
        self.assertTrue(standing_applied(state.standing, 'showdup'))
        again = SearchState.from_params(MultiDict(
            [tuple(pair.split('=', 1)) for pair in params.split('&')]))
        self.assertTrue(standing_applied(again.standing, 'showdup'),
                        'and its stored spelling still says so')
        titles = sorted(r.title for r in search(state, SearchContext.build()).rows)
        self.assertEqual(titles, ['Show on Elsewhere', 'Show on FS1 HD'])


if __name__ == '__main__':
    unittest.main()
