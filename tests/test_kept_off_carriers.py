"""A game's showing and a sports channel's play stand on a row a "this copy only" keep-off
answer does not name (dev/changelog/2045, dev/docs/BUGS.md 2026-12-16).

  - ShowingTests: Record's showing of the game stands on a row that is not kept off, and a
    game read from a channel's name is taken from one too.
  - PlayTests: a sports channel's play passes the kept-off row over for its stream's other
    row, goes on to the next channel before a stream whose every row is kept off, and takes
    one of those rows only when it is all there is, saying so.
  - GameChannelTests: a recording whose feed died moves to the next channel's other row
    when the row it shows as is kept off the game.

The recorder's side is in tests/test_recording_stream_copies.py (KeptOff*Tests) and
tests/test_group_stream_copies.py (KeptOffGroupTests); a rule's in
tests/test_auto_rules_sports.py (KeptOffRuleTests).

Throwaway temp SQLite DB; no network and no ffmpeg.

    python3 -m unittest tests.test_kept_off_carriers
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support import seed  # noqa: E402
from tests.support.game_rig import GameCase  # noqa: E402
from tests.support.kept_off import keep_off  # noqa: E402
from app import auto_rules, db, output_feed  # noqa: E402
from app.auto_rules_sports import GameIndex  # noqa: E402
from app.database import (  # noqa: E402
    SPORTS_AIRING_FIRST, SPORTS_MATCH_KIND_CHANNEL_NAME, SPORTS_MATCH_STRONG, SportsMatch)


class _Streams(GameCase):

    def stream(self, name='Sport 2'):
        """One stream on two accounts listing the game; the first row is the one it shows as."""
        lead = self.channel(name, 80)
        copy = self.channel(f'{name} (other login)', 60)
        seed.one_stream(lead, copy)
        self.lists(lead, self.lead_start)
        return lead, copy


class ShowingTests(_Streams):

    def test_records_showing_stands_on_the_row_that_is_not_kept_off(self):
        lead, copy = self.stream()
        self.assertEqual(auto_rules.game_sources(self.event.id, self.now).pick.showing.channel_id,
                         lead.id)
        keep_off(self.event, lead)
        found = auto_rules.game_sources(self.event.id, self.now)
        self.assertEqual(found.pick.showing.channel_id, copy.id)
        self.assertEqual(found.pick.showing.channel_name, copy.name)
        self.assertEqual([s.channel_id for s in found.sources], [copy.id])

    def test_an_answer_about_another_game_moves_nothing(self):
        lead, _copy = self.stream()
        keep_off(self.other, lead)
        self.assertEqual(auto_rules.game_sources(self.event.id, self.now).pick.showing.channel_id,
                         lead.id)

    def test_a_game_read_from_a_channels_name_is_taken_from_a_row_not_kept_off(self):
        lead = self.channel('PFL 01: Pretend Grand Final Race 35', 80)
        copy = self.channel('Event 01', 60)
        seed.one_stream(lead, copy)
        db.session.add(SportsMatch(
            event_id=self.event.id, provider_channel_id=seed.stream_of(lead),
            kind=SPORTS_MATCH_KIND_CHANNEL_NAME, strength=SPORTS_MATCH_STRONG,
            airing=SPORTS_AIRING_FIRST, program_title=lead.name, title_key='',
            reason='Named on the channel.'))
        db.session.commit()
        [named] = GameIndex.load([self.league.id], self.now).named_by[self.event.id]
        self.assertEqual((named.channel_id, named.stands_in_for), (lead.id, None))
        keep_off(self.event, lead)
        [named] = GameIndex.load([self.league.id], self.now).named_by[self.event.id]
        self.assertEqual((named.channel_id, named.stands_in_for), (copy.id, lead.id))
        self.assertEqual(named.account_id, copy.account_id)
        self.assertEqual(named.source_name, lead.name, 'the name that was read is the lead row\'s')


class PlayTests(_Streams):

    def member(self, *channel_ids, report=None):
        sources = [SimpleNamespace(group_id=None, channel_id=cid) for cid in channel_ids]
        return output_feed.sports_member_now(sources, set(), None, report=report,
                                             event_id=self.event.id)[0]

    def test_the_play_takes_another_accounts_row_of_the_stream(self):
        lead, copy = self.stream()
        self.assertEqual(self.member(lead.id).id, lead.id)
        keep_off(self.event, lead)
        report = {}
        self.assertEqual(self.member(lead.id, report=report).id, copy.id)
        self.assertFalse(report['kept_off'])

    def test_the_play_goes_on_to_the_next_channel_before_a_kept_off_row(self):
        lead, copy = self.stream()
        other = self.channel('Sport 506', 40)
        keep_off(self.event, lead, copy)
        self.assertEqual(self.member(lead.id, other.id).id, other.id)

    def test_with_nothing_else_the_play_takes_the_kept_off_row_and_says_so(self):
        lead, copy = self.stream()
        keep_off(self.event, lead, copy)
        report = {}
        self.assertEqual(self.member(lead.id, report=report).id, lead.id)
        self.assertTrue(report['kept_off'])


class GameChannelTests(GameCase):
    """A recording of the game on the lone event channel, whose feed dies, and the wider
    listing's first channel on two accounts."""

    def wider(self):
        lone = self.channel('Event 12')
        self.lists(lone, self.lead_start)
        lead, copy = self.channel('Sport 2', 80), self.channel('Sport 2 (other login)', 60)
        seed.one_stream(lead, copy)
        self.lists(lead, self.wide_start, hours=3.5)
        return lone, lead, copy

    def test_without_an_answer_the_next_channel_is_the_row_it_shows_as(self):
        lone, lead, _copy = self.wider()
        _moved, rec = self.fail_over(self.recording(lone))
        self.assertEqual(rec.channel_id, lead.id)

    def test_the_next_channel_is_its_other_row_when_the_lead_is_kept_off_the_game(self):
        lone, lead, copy = self.wider()
        keep_off(self.event, lead)
        moved, rec = self.fail_over(self.recording(lone))
        self.assertTrue(moved)
        self.assertEqual(rec.channel_id, copy.id)


if __name__ == '__main__':
    unittest.main()
