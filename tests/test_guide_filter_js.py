"""Tier 0 - the TV Guide's Filter, which replaced its own Tags and Length panels and the
Search all button (mockup 105, dev/changelog/2116).

Runs the shipped util.js + filter-bar.js + guide.js against the markup and the
/api/guide/epg payload the real routes produced (tests/support/guide_status_line.mjs drives
it and reports). Each case applies Filter entries and reads which listings stay lit, which
is the dimmer every other consumer agrees with (programMatches): Length is five fixed
lengths, Recording reads a cell's recording, Account and Provider read the row's account by
id (two accounts may share a name), an account on no provider is its own, and the line under
the toolbar offers the whole guide only while a search or a filter is on.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import db, Provider  # noqa: E402
from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO, 'tests', 'support', 'guide_status_line.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

_RESULT = None


def _epg(client, channel_id=None):
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    url = (f'/api/guide/epg?start={now - timedelta(hours=1):%Y-%m-%dT%H:%M:%S}'
           f'&end={now + timedelta(hours=24):%Y-%m-%dT%H:%M:%S}')
    if channel_id is not None:
        url += f'&channel_id={channel_id}'
    return client.get(url).get_json()


def _observe():
    global _RESULT
    if _RESULT is not None:
        return _RESULT
    t = make_test_app()
    tmp = tempfile.mkdtemp(prefix='guide_filter_js_')
    try:
        with t.app.app_context():
            prov = Provider(name='Northwind')
            db.session.add(prov)
            db.session.flush()
            alpha = seed.make_account(name='Alpha')
            alpha.provider_id = prov.id
            beta = seed.make_account(name='Beta')
            one = seed.make_channel(alpha, stream_id=1, name='Channel One', in_guide=True)
            two = seed.make_channel(beta, stream_id=2, name='Channel Two', in_guide=True)
            # Gamma carries Channel One's stream too, on no provider: the row is drawn as
            # Alpha's, and is still Gamma's for Filter.
            gamma = seed.make_account(name='Gamma')
            seed.make_channel(gamma, stream_id=1, name='Channel One',
                              provider_channel_id=seed.stream_of(one))
            seed.make_epg_entry(one, title='Short News', offset_minutes=30, duration_minutes=20,
                                rating='TV-PG')
            game = seed.make_epg_entry(one, title='Big Game', offset_minutes=120,
                                       duration_minutes=200, rating='TV-PG')
            seed.make_epg_entry(two, title='Movie', offset_minutes=60, duration_minutes=90,
                                rating='TV-14')
            db.session.flush()
            seed.make_recording(status='SCHEDULED', channel_id=one.id,
                                start_time=game.start_time, stop_time=game.stop_time)
            db.session.commit()
            ids = {'alpha': str(alpha.id), 'beta': str(beta.id), 'gamma': str(gamma.id)}
            pages = {
                'guide': t.client.get('/guide').get_data(as_text=True),
                'channel': t.client.get(f'/channels/{one.id}').get_data(as_text=True),
            }
            guide_epg = _epg(t.client)
            one_epg = _epg(t.client, one.id)
        for name, html in pages.items():
            with open(os.path.join(tmp, f'{name}.html'), 'w', encoding='utf-8') as f:
                f.write(html)
        g = {'page': 'guide', 'epg': guide_epg}
        cases = {
            'none': g,
            'short': {**g, 'filters': [['len', 'u30']]},
            'beta': {**g, 'filters': [['acct', ids['beta']]]},
            'gamma': {**g, 'filters': [['acct', ids['gamma']]]},
            'gamma_provider': {**g, 'filters': [['prov', 'Gamma (no provider)']]},
            'northwind': {**g, 'filters': [['prov', 'Northwind']]},
            'no_provider': {**g, 'filters': [['prov', 'Beta (no provider)']]},
            'scheduled': {**g, 'filters': [['rec', 'scheduled']]},
            'not_scheduled': {**g, 'filters': [['rec', 'scheduled', 'not']]},
            'rated_14': {**g, 'filters': [['rating', 'TV-14']]},
            'and_across': {**g, 'filters': [['prov', 'Northwind'], ['len', 'u30']]},
            'words': {**g, 'text': 'game'},
            'channel': {'page': 'channel', 'epg': one_epg, 'filters': [['len', 'o3']]},
            'nothing': {**g, 'filters': [['rating', 'TV-14'], ['len', 'u30']]},
            'channel_nothing': {'page': 'channel', 'epg': one_epg, 'filters': [['rating', 'TV-14']]},
        }
        with open(os.path.join(tmp, 'cases.json'), 'w', encoding='utf-8') as f:
            json.dump(cases, f)
        proc = subprocess.run(['node', HARNESS, tmp, REPO],
                              capture_output=True, text=True, timeout=120, cwd=REPO)
        if proc.returncode != 0:
            raise AssertionError(f'harness failed:\n{proc.stderr[-4000:]}')
        _RESULT = json.loads(proc.stdout)
        return _RESULT
    finally:
        t.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class GuideFilterTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.obs = _observe()

    def lit(self, case):
        return sorted(self.obs[case]['lit'])

    def test_every_case_booted_clean(self):
        for name, case in self.obs.items():
            self.assertEqual(case['errors'], [], name)

    def test_nothing_on_lights_everything_and_hides_the_line(self):
        self.assertEqual(self.lit('none'), ['Big Game', 'Movie', 'Short News'])
        self.assertTrue(self.obs['none']['searchall']['hidden'])

    def test_the_guide_offers_every_filter_with_its_values(self):
        v = self.obs['none']['values']
        self.assertEqual(sorted(v), ['acct', 'chan', 'len', 'mark', 'prov', 'rating', 'rec', 'tag'])
        self.assertEqual(v['acct'], ['Alpha', 'Beta', 'Gamma'])
        self.assertEqual(v['prov'], ['Beta (no provider)', 'Gamma (no provider)', 'Northwind'])
        self.assertEqual(v['rec'], ['Recording now', 'Scheduled', 'Recorded', 'Failed'])
        self.assertEqual(len(v['len']), 5)
        self.assertEqual(v['rating'], ['TV-14', 'TV-PG'])

    def test_length_is_one_of_five_lengths(self):
        self.assertEqual(self.lit('short'), ['Short News'])

    def test_account_matches_by_id(self):
        self.assertEqual(self.lit('beta'), ['Movie'])

    def test_account_matches_every_account_that_carries_the_stream(self):
        self.assertEqual(self.lit('gamma'), ['Big Game', 'Short News'])
        self.assertEqual(self.lit('gamma_provider'), ['Big Game', 'Short News'])

    def test_provider_matches_every_account_on_it(self):
        self.assertEqual(self.lit('northwind'), ['Big Game', 'Short News'])

    def test_an_account_on_no_provider_is_its_own(self):
        self.assertEqual(self.lit('no_provider'), ['Movie'])

    def test_recording_reads_the_cells_recording(self):
        self.assertEqual(self.lit('scheduled'), ['Big Game'])
        self.assertEqual(self.lit('not_scheduled'), ['Movie', 'Short News'])

    def test_rating(self):
        self.assertEqual(self.lit('rated_14'), ['Movie'])

    def test_different_filters_and(self):
        self.assertEqual(self.lit('and_across'), ['Short News'])

    def test_a_filter_shows_the_line_offering_the_whole_guide(self):
        line = self.obs['short']['searchall']
        self.assertFalse(line['hidden'])
        self.assertIn('Filtering the 2 rows of your guide.', line['text'])
        self.assertIn('Search whole guide', line['text'])
        self.assertNotIn('q=', line['href'])

    def test_words_carry_into_the_whole_guide_search(self):
        line = self.obs['words']['searchall']
        self.assertFalse(line['hidden'])
        self.assertIn('Searching the 2 rows of your guide for "game".', line['text'])
        self.assertIn('grain=airings', line['href'])
        self.assertTrue(line['href'].endswith('q=game'))

    def test_a_filter_that_matches_nothing_keeps_the_span_above_the_grid(self):
        """dev/docs/BUGS.md 2026-12-26: the hidden grid measured zero wide and the readout
        said one time twice, "4:00 PM - 4:00 PM". The TV Guide and a channel's What's on."""
        shown = self.obs['none']['readout']
        self.assertRegex(shown, r'^\S.* - \S')
        for name in ('nothing', 'channel_nothing'):
            case = self.obs[name]
            self.assertTrue(case['empty_state'], name)
            start, _, stop = case['readout'].partition(' - ')
            self.assertTrue(start and stop, case['readout'])
            self.assertNotEqual(start, stop, name)
        self.assertEqual(self.obs['nothing']['readout'], shown)

    def test_a_channels_whats_on_offers_only_what_is_about_a_program(self):
        case = self.obs['channel']
        self.assertEqual(sorted(case['values']), ['len', 'mark', 'rating', 'rec', 'tag'])
        self.assertEqual(sorted(case['lit']), ['Big Game'])
        self.assertIn("Search this channel's whole guide", case['searchall']['text'])


class RecordingValuesNameEveryStatusTests(unittest.TestCase):
    """Filter's Recording table names every recording status, so a status added later is a
    red test here, not a console error and a value no program can match."""

    def test_every_rec_status_is_named(self):
        import re
        from app.database import status_vocabularies
        with open(os.path.join(REPO, 'static', 'js', 'guide.js'), encoding='utf-8') as f:
            src = f.read()
        body = re.search(r'const FILTER_REC_KIND = \{(.*?)\};', src, re.S)
        self.assertIsNotNone(body)
        named = set(re.findall(r'([A-Z_]+):', body.group(1)))
        self.assertEqual(named, set(status_vocabularies()['REC_STATUS'].values()))


if __name__ == '__main__':
    unittest.main()
