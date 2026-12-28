"""The summary of a game's channels on a league's page and the Sports page (app/game_check.py
summaries(), app/sports_view.py summary_view(), templates/_game_summary.html, dev/changelog/1838).

Over the channels the page counts as carrying a game (sports_match.carrying_channels(), the same set
as game_counts()['carrying']), each one's latest health check: how many work, failed or have no
result, the league's recording quality over them, and the best health among those that work. Made-up
leagues, teams and channels; throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_game_summary
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.seed import stream_of as _pc_of
from tests.support.app import make_test_app  # noqa: E402
from tests.support.iocount import IOCounter, all_engines  # noqa: E402
from tests.support.seed import make_account, make_channel, make_channel_test, make_epg_entry  # noqa: E402
from tests.support.seed import one_stream  # noqa: E402

from app import db, game_check, sports_match, sports_view  # noqa: E402
from app.database import (  # noqa: E402
    SCOPE_STREAM, SportsEvent, SportsFollow, SportsLeague, SportsMatch, SportsState,
)

FMT = {'sports_data': {'game_times': {'record_quality': 'format', 'record_format': '1920x1080@60'}}}
HIGHEST = {'sports_data': {'game_times': {'record_quality': 'highest_resolution'}}}
HEALTHIEST = {'sports_data': {'game_times': {'record_quality': 'healthiest'}}}


class SummaryCase(unittest.TestCase):
    def setUp(self):
        self.t = make_test_app(csrf=False)
        self.addCleanup(self.t.cleanup)
        self.t.sandbox_config({'display': {'timezone': 'America/New_York', 'time_format': '12h'}})
        self.now = datetime.utcnow().replace(microsecond=0)
        self.kickoff = self.now + timedelta(hours=3)
        self.league = SportsLeague(tsdb_id=9001, name='Pretend Hockey League', sport='Ice Hockey',
                                   match_terms=json.dumps(['Pretend Hockey League', 'PHL']))
        db.session.add(self.league)
        db.session.flush()
        db.session.add(SportsFollow(league_id=self.league.id, team_tsdb_id=0, rule_id=0))
        self.account = make_account()
        self.n = 0
        self.event = self.game()
        db.session.commit()

    def game(self, offset=timedelta(0)):
        self.n += 1
        start = self.kickoff + offset
        e = SportsEvent(tsdb_id=7000 + self.n, league_id=self.league.id, name=f'g{self.n}', home_team_id=1,
                        away_team_id=2, home_name='Ironvale Bears', away_name='Harborview Gulls', start_at=start,
                        local_date=start.date(), guide_start=start)
        db.session.add(e)
        db.session.flush()
        return e

    def carrier(self, event=None, airing='first', strength='strong', start=None, health=None):
        """A channel with a guide listing of the game that the page counts as carrying it, unless
        `airing`, `strength` or `start` say otherwise."""
        event = event or self.event
        self.n += 1
        ch = make_channel(self.account, name=f'PHL {self.n}')
        ch.health_score = health
        start = start or event.guide_start
        make_epg_entry(ch, title='PHL Hockey', start_time=start, duration_minutes=180)
        db.session.add(SportsMatch(event_id=event.id, provider_channel_id=_pc_of(ch), kind='guide', program_start_time=start,
                                   program_stop_time=start + timedelta(hours=3), title_key='phl hockey',
                                   program_title='PHL Hockey', program_sub_title='Harborview Gulls at Ironvale Bears',
                                   strength=strength, airing=airing, reason='Matched.'))
        db.session.flush()
        return ch

    def check(self, ch, status, res=None, fps=None, ago=timedelta(hours=1), **kw):
        at = self.now - ago
        kw.setdefault('test_ended_at', at)
        return make_channel_test(ch, all_null=False, status=status, resolution=res, fps=fps,
                                 test_started_at=at - timedelta(seconds=45), **kw)

    def summary(self, cfg=None, event=None):
        db.session.commit()
        event = event or self.event
        return game_check.summaries([event], cfg or {}, self.now).get(event.id)

    def view(self, cfg=None):
        return sports_view.summary_view(self.summary(cfg), self.league.name, 'game', self.now)


class CountsTests(SummaryCase):
    def test_the_counts_cover_the_channels_the_page_counts_and_add_up(self):
        works = self.carrier()
        failed = self.carrier()
        stopped = self.carrier()
        self.carrier()
        replay = self.carrier(airing='replay')
        loose = self.carrier(strength='weak')
        self.check(works, 'COMPLETED', '1920x1080', 60)
        self.check(failed, 'FAILED')
        self.check(stopped, 'CANCELLED')
        for ch in (replay, loose):
            self.check(ch, 'COMPLETED', '1920x1080', 60)
        s = self.summary()
        counts = sports_match.game_counts([self.event.id], self.now)[self.event.id]
        self.assertEqual(s.carrying, counts['carrying'])
        self.assertEqual((s.carrying, s.works, s.failed, s.unchecked), (4, 1, 1, 2))
        self.assertEqual(s.works + s.failed + s.unchecked, s.carrying)

    def test_a_check_running_now_is_no_result_yet(self):
        ch = self.carrier()
        self.check(ch, 'FAILED', test_ended_at=None)
        s = self.summary()
        self.assertEqual((s.works, s.failed, s.unchecked), (0, 0, 1))

    def test_only_the_latest_check_counts(self):
        ch = self.carrier()
        self.check(ch, 'FAILED', ago=timedelta(days=2))
        self.check(ch, 'COMPLETED', '1280x720', 60, ago=timedelta(hours=2))
        s = self.summary()
        self.assertEqual((s.works, s.failed), (1, 0))
        self.assertEqual(s.newest, self.now - timedelta(hours=2))

    def test_a_check_counts_however_old_it_is(self):
        ch = self.carrier()
        self.check(ch, 'COMPLETED', '1280x720', 60, ago=timedelta(days=90))
        self.assertEqual(self.summary().works, 1)

    def test_a_game_nothing_carries_has_no_summary(self):
        self.carrier(airing='replay')
        self.assertIsNone(self.summary())

    def test_the_best_health_is_among_the_ones_that_work(self):
        good = self.carrier(health=72)
        self.check(good, 'COMPLETED', '1280x720', 60)
        bad = self.carrier(health=95)
        self.check(bad, 'FAILED')
        unscored = self.carrier()
        self.check(unscored, 'COMPLETED', '1280x720', 60)
        self.assertEqual(self.summary().health, 72)

    def test_every_game_on_a_page_is_read_together(self):
        """One fixed handful of queries for the page, however many games and leagues (CLAUDE.md "No
        hidden I/O in per-row loops"). The two leagues rank on bitrate in two ways, so each needs
        the recency window, and it is still read once."""
        other = SportsLeague(tsdb_id=9002, name='Pretend Ball League', sport='Ice Hockey',
                             match_terms=json.dumps(['Pretend Ball League']))
        db.session.add(other)
        db.session.flush()
        games = [self.event] + [self.game(timedelta(minutes=10 * i)) for i in range(1, 4)]
        games[1].league_id = games[3].league_id = other.id
        cfg = {'sports_data': {'game_times': {'leagues': {
            '9001': {'record_quality': 'highest_bitrate'}, '9002': {'record_quality': 'balanced'}}}}}
        for g in games:
            for _ in range(3):
                self.check(self.carrier(g), 'COMPLETED', '1920x1080', 60)
        db.session.commit()

        def count(events, cfg=cfg):
            # The page hands summaries() rows it has just read; the commit above expired these.
            events = SportsEvent.query.filter(SportsEvent.id.in_([e.id for e in events])).all()
            with IOCounter(all_engines()) as c:
                out = game_check.summaries(events, cfg, self.now)
            return c.queries, out
        one, small = count(games[:1])
        many, big = count(games)
        self.assertGreater(one, 0, 'the counter sees the queries')
        self.assertEqual(one, many)
        plain, _ = count(games, HEALTHIEST)
        # Two queries: which of the channels share a stream with another row, and the tests
        # (app/test_lookup.py reads a copy's measurements into the window, dev/changelog/1884).
        self.assertEqual(many, plain + 2, 'the bitrate window is read, and read once')
        self.assertEqual(len(big), 4)
        self.assertTrue(all(s.works == 3 for s in big.values()))



class ProviderStreamTests(SummaryCase):
    """dev/docs/BUGS.md 2026-12-04 @ 09:05:08 AM: the summary counted each account's copy of one
    provider stream as its own channel ("None of the 276 checked yet" for 96 streams). It counts
    streams now, and a stream works when any copy's latest check worked (dev/changelog/1879)."""

    def copies(self, n):
        """`n` carriers that are one stream, as the duplicate fold stores it."""
        chans = [self.carrier() for _ in range(n)]
        one_stream(*chans)
        db.session.flush()
        return chans

    def test_copies_of_one_stream_are_one_channel(self):
        one = self.copies(3)
        other = self.copies(2)
        self.carrier()
        self.check(one[0], 'FAILED')
        self.check(one[1], 'COMPLETED', '1920x1080', 60)
        self.check(other[0], 'FAILED')
        self.check(other[1], 'FAILED')
        s = self.summary(FMT)
        self.assertEqual((s.carrying, s.works, s.failed, s.unchecked), (3, 1, 1, 1))
        self.assertEqual(s.at, 1)
        self.assertEqual(sports_view._summary_counts(s), '1 works, 1 failed, 1 not checked')
        tip = sports_view.summary_view(s, self.league.name, 'game', self.now)['tip']
        self.assertIn(sports_view.COUNTED_ONCE, tip)
        self.assertIn('works when any of them worked', tip)

    def test_a_working_stream_counts_the_account_its_check_ran_on(self):
        """An automatic check that wants channels working on several accounts reads this between
        its passes. Every account that carries a working stream was counted, tried or not
        (dev/docs/BUGS.md 2026-12-28)."""
        accounts = [self.account, make_account(name='Second'), make_account(name='Third')]

        def on_each(n):
            chans = []
            for self.account in accounts[:n]:
                chans.append(self.carrier())
            one_stream(*chans)
            db.session.flush()
            return chans
        one, two = on_each(3), on_each(2)
        self.check(one[0], 'COMPLETED', '1920x1080', 60, scope=SCOPE_STREAM)
        s = self.summary()
        self.assertEqual((s.works, s.working_accounts), (1, frozenset({one[0].account_id})))
        self.check(two[1], 'COMPLETED', '1920x1080', 60, scope=SCOPE_STREAM)
        self.assertEqual(self.summary().working_accounts, frozenset({one[0].account_id, two[1].account_id}))

    def test_nothing_checked_counts_streams(self):
        self.copies(4)
        self.carrier()
        self.assertEqual(sports_view._summary_counts(self.summary()), 'None of the 2 checked yet')


class QualityTests(SummaryCase):
    def test_channels_working_at_the_chosen_format_are_counted(self):
        for res, fps in (('1920x1080', 60), ('1920x1080', 60), ('1280x720', 60)):
            self.check(self.carrier(), 'COMPLETED', res, fps)
        self.carrier()
        s = self.summary(FMT)
        self.assertEqual(s.at, 2)
        self.assertEqual(sports_view._summary_badge(s), ('b-done', '2 work at 1920x1080 @ 60'))

    def test_none_working_at_the_chosen_format_says_so(self):
        self.check(self.carrier(), 'COMPLETED', '1280x720', 60)
        self.carrier()
        self.assertEqual(sports_view._summary_badge(self.summary(FMT)), ('b-warn', 'None working at 1920x1080 @ 60 yet'))

    def test_every_channel_measuring_another_format_is_the_override(self):
        self.check(self.carrier(), 'COMPLETED', '1280x720', 60)
        self.check(self.carrier(), 'COMPLETED', '1280x720', 30)
        s = self.summary(FMT)
        self.assertTrue(s.quality.override)
        self.assertEqual(sports_view._summary_badge(s), ('b-warn', 'None at 1920x1080 @ 60'))

    def test_highest_resolution_lands_on_the_largest_picture_measured(self):
        self.check(self.carrier(), 'COMPLETED', '1920x1080', 60)
        self.check(self.carrier(), 'COMPLETED', '1280x720', 60)
        s = self.summary(HIGHEST)
        self.assertEqual((s.quality.key, s.at), (('1920x1080', 60), 1))

    def test_no_format_preference_names_the_best_picture_and_judges_nothing(self):
        self.check(self.carrier(), 'COMPLETED', '1280x720', 60)
        self.check(self.carrier(), 'COMPLETED', '1920x1080', 30)
        s = self.summary(HEALTHIEST)
        self.assertEqual(sports_view._summary_badge(s), ('gsum-fmt', 'Best picture 1920x1080 @ 30'))

    def test_nothing_checked_draws_no_quality_badge(self):
        self.carrier()
        self.carrier()
        for cfg in (FMT, HIGHEST, HEALTHIEST):
            self.assertIsNone(sports_view._summary_badge(self.summary(cfg)), cfg)


class WordsTests(SummaryCase):
    def test_nothing_checked(self):
        for _ in range(3):
            self.carrier()
        v = self.view()
        self.assertEqual(v['text'], 'None of the 3 checked yet')
        self.assertEqual(v['segs'], [('untested', 3)])
        self.assertIn('3 channels carry this game live.', v['tip'])
        self.assertIn('None have been checked yet.', v['tip'])

    def test_some_checked(self):
        self.check(self.carrier(health=91), 'COMPLETED', '1920x1080', 60)
        self.check(self.carrier(), 'FAILED')
        self.carrier()
        self.carrier()
        v = self.view(FMT)
        self.assertEqual(v['text'], '1 works, 1 failed, 2 not checked')
        self.assertEqual(v['segs'], [('pass', 1), ('fail', 1), ('untested', 2)])
        self.assertEqual(v['health'], 91)
        self.assertIn('however long ago it ran; the newest here ran 1 hour ago', v['tip'])
        self.assertIn("Recording quality for Pretend Hockey League, judged over every account's copy: A format you "
                      'choose', v['tip'])
        self.assertIn('1 of the 1 that work measured it.', v['tip'])
        self.assertIn('Best health 91', v['tip'])

    def test_all_checked(self):
        self.check(self.carrier(), 'COMPLETED', '1920x1080', 60)
        self.check(self.carrier(), 'COMPLETED', '1920x1080', 60)
        self.assertEqual(self.view()['text'], 'All 2 checked: 2 work')


class PagesTests(SummaryCase):
    def setUp(self):
        super().setUp()
        db.session.add(SportsState(id=1, last_match_at=self.now))
        self.check(self.carrier(health=88), 'COMPLETED', '1920x1080', 60)
        self.check(self.carrier(), 'FAILED')
        self.carrier()
        db.session.commit()

    def get(self, path):
        db.session.remove()
        r = self.t.client.get(path)
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    def test_the_league_page_draws_it_under_where_its_on(self):
        text = self.get(f'/sports/{self.league.id}')
        self.assertIn('Live on 3 channels', text)
        self.assertIn('<span class="gsum-text">1 works, 1 failed, 1 not checked</span>', text)
        self.assertIn('class="stackbar-seg pass" style="flex:1"', text)
        self.assertIn('hb-good', text)
        cell = text[text.index('class="row-check ev-where"'):]
        self.assertLess(cell.index('class="gsum'), cell.index('class="row-acts"'), 'the summary is in the row\'s Where it\'s on cell')

    def test_the_sports_page_draws_it_under_the_games_count(self):
        text = self.get('/sports')
        nxt = text[text.index('class="row-check ev-where"'):]
        nxt = nxt[:nxt.index('class="row-acts"')]
        self.assertIn('Live on 3 channels', nxt)
        self.assertIn('1 works, 1 failed, 1 not checked', nxt)


class PageCostTests(SummaryCase):
    """What the Sports page builds per channel carrying its games: thousands on a busy Sunday
    (dev/changelog/2391)."""

    def test_no_whole_channel_or_check_is_built_for_a_carrying_channel(self):
        from sqlalchemy import event
        from app.database import Channel, ChannelTest
        for _ in range(3):
            self.check(self.carrier(), 'COMPLETED', '1920x1080', 60)
        db.session.commit()
        db.session.remove()
        built = []

        def note(target, _context):
            built.append(type(target).__name__)
        for model in (Channel, ChannelTest):
            event.listen(model, 'load', note)
            self.addCleanup(event.remove, model, 'load', note)
        page = self.t.client.get('/sports').get_data(as_text=True)
        self.assertIn('3 of 3', page.replace('All 3', '3 of 3'))
        self.assertEqual(built, [])

    def test_a_games_start_is_worked_out_once_not_per_listing(self):
        from unittest import mock
        from app import sports_feed
        at = self.kickoff
        listings = [(i, 1, at, at + timedelta(hours=3), at) for i in range(50)]
        listings += [(98, 1, at, None, at), (99, 1, at, at + timedelta(hours=3), at - timedelta(hours=6))]
        with mock.patch.object(sports_feed, '_anchor', wraps=sports_feed._anchor) as anchor:
            mine = sports_feed._game_listings(self.event, listings)
        self.assertEqual([r[0] for r in mine], list(range(50)))
        self.assertEqual(anchor.call_count, 1)


class HealthBandTests(SummaryCase):
    """dev/docs/BUGS.md 2026-12-18 @ 10:57:18 AM: the game summary's health badge was always Poor's
    color, red at 100, on the league page and the Sports page, since the pages imported the row
    parts without their context and the badge's band lookup got no bands."""

    def setUp(self):
        super().setUp()
        db.session.add(SportsState(id=1, last_match_at=self.now))
        self.check(self.carrier(health=100), 'COMPLETED', '1920x1080', 60)
        db.session.commit()

    def badge(self, path):
        db.session.remove()
        text = self.t.client.get(path).get_data(as_text=True)
        gsum = text[text.index('<span class="gsum'):]
        gsum = gsum[:gsum.index('class="row-acts"')]
        import re
        found = re.search(r'<span class="badge (hb-[a-z]+)"><svg class="icon" data-icon="health-score"', gsum)
        self.assertIsNotNone(found, gsum)
        return found.group(1)

    def want(self):
        from app import health_bands
        from app.config import load_config
        return f'hb-{health_bands.band_for(100, health_bands.resolve_bands(load_config()))}'

    def test_the_league_page_colors_100_by_its_band(self):
        self.assertEqual(self.badge(f'/sports/{self.league.id}'), self.want())
        self.assertNotEqual(self.want(), 'hb-poor')

    def test_the_sports_page_colors_100_by_its_band(self):
        self.assertEqual(self.badge('/sports'), self.want())


class GuideCellWordsTests(SummaryCase):
    """The Where it's on cell past its count is one short line (dev/changelog/1838): the other
    channels and the event channels naming the game, with what "other" holds in a tooltip."""

    def test_other_channels_are_one_line_with_a_tooltip(self):
        self.carrier()
        self.carrier()
        self.carrier(airing='replay', start=self.kickoff + timedelta(hours=5))
        self.carrier(strength='weak')
        db.session.commit()
        counts = sports_match.game_counts([self.event.id], self.now)
        cell = sports_view._guide_cell(self.event, counts[self.event.id], {'channels': 2, 'wrong': 0}, self.now,
                                       self.now + timedelta(days=7), self.now, None)
        self.assertEqual((cell['text'], cell['sub']), ('Live on 2 channels', ''))
        self.assertEqual(cell['also'], 'Also named by 2 other channels and 2 event channels')
        # The tooltip names each kind the dialog has a section for (dev/changelog/1845).
        self.assertTrue(cell['also_tip'].startswith('2 other channels: 1 replay and 1 looser match. '))


class AfterTheGameTests(SummaryCase):
    """dev/docs/BUGS.md 2026-12-05 @ 10:32:54 PM: a game whose listings had all ended drew no
    summary, though its health check (game_check.event_walk()) had checked the channels that
    carried it at its start, so the league page showed no bar for a game it had just checked."""

    def setUp(self):
        super().setUp()
        # Started four hours ago in three-hour listings: every listing of it is over.
        self.event = self.game(self.now - timedelta(hours=4) - self.kickoff)
        db.session.commit()

    def test_a_game_that_is_over_is_summed_over_the_channels_that_carried_it_at_its_start(self):
        works = self.carrier(health=81)
        failed = self.carrier()
        self.carrier()
        self.check(works, 'COMPLETED', '1920x1080', 60)
        self.check(failed, 'FAILED')
        self.check(self.carrier(airing='replay'), 'COMPLETED', '1920x1080', 60)
        self.check(self.carrier(strength='weak'), 'COMPLETED', '1920x1080', 60)
        self.assertEqual(sports_match.game_counts([self.event.id], self.now)[self.event.id]['carrying'], 0)
        s = self.summary()
        self.assertIsNotNone(s)
        self.assertTrue(s.at_start)
        self.assertEqual((s.carrying, s.works, s.failed, s.unchecked, s.health), (3, 1, 1, 1, 81))

    def test_a_game_carried_now_is_not_read_at_its_start(self):
        live = self.game()
        self.check(self.carrier(live), 'COMPLETED', '1920x1080', 60)
        s = self.summary(event=live)
        self.assertFalse(s.at_start)
        self.assertEqual(s.carrying, 1)

    def test_a_game_that_has_not_started_is_never_read_at_its_start(self):
        ahead = self.game()
        self.carrier(ahead, airing='replay')
        self.assertIsNone(self.summary(event=ahead))

    def test_the_tooltip_says_the_channels_carried_it_at_its_start(self):
        self.check(self.carrier(), 'COMPLETED', '1920x1080', 60)
        v = self.view()
        self.assertEqual(v['text'], 'Checked: 1 works')
        self.assertTrue(v['tip'].startswith('No channel carries this game live now. These are the 1 channel that '
                                            'carried it at its start'), v['tip'])

    def test_over_games_are_read_together(self):
        """One more query for every game that is over, however many (CLAUDE.md "No hidden I/O in
        per-row loops")."""
        games = [self.event] + [self.game(self.event.start_at - self.kickoff - timedelta(minutes=10 * i))
                                for i in range(1, 4)]
        for g in games:
            for _ in range(2):
                self.check(self.carrier(g), 'COMPLETED', '1920x1080', 60)
        db.session.commit()

        def count(events):
            events = SportsEvent.query.filter(SportsEvent.id.in_([e.id for e in events])).all()
            with IOCounter(all_engines()) as c:
                out = game_check.summaries(events, {}, self.now)
            return c.queries, out
        one, _ = count(games[:1])
        many, out = count(games)
        self.assertEqual(one, many)
        self.assertEqual(len(out), 4)
        self.assertTrue(all(s.at_start and s.works == 2 for s in out.values()))

    def test_the_league_page_draws_the_bar_for_a_game_that_is_over(self):
        db.session.add(SportsState(id=1, last_match_at=self.now))
        self.check(self.carrier(), 'COMPLETED', '1920x1080', 60)
        self.check(self.carrier(), 'FAILED')
        db.session.commit()
        league_id = self.league.id
        db.session.remove()
        r = self.t.client.get(f'/sports/{league_id}')
        self.assertEqual(r.status_code, 200)
        text = r.get_data(as_text=True)
        self.assertIn('None carrying it live: 2 already aired', text)
        self.assertIn('<span class="gsum-text">All 2 checked: 1 works, 1 failed</span>', text)

    def test_the_listings_dialog_puts_it_on_the_aired_section(self):
        self.check(self.carrier(), 'COMPLETED', '1920x1080', 60)
        db.session.commit()
        view = sports_view.listings_view(self.event, self.league, {}, self.now, None, False)
        self.assertEqual(view['summary_kind'], sports_match.LISTING_AIRED)
        self.assertEqual(view['summary']['text'], 'Checked: 1 works')


if __name__ == '__main__':
    unittest.main()
