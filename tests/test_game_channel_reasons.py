"""Every channel on a game's list says how it got there and why it is in its place, and a group's
member with no guide is not taken for a game the group is plainly regional for (dev/docs/BUGS.md
2026-12-22 @ 12:09:05 PM, dev/changelog/2187).

On prod the check of a hockey game tested a basketball team's channel with no guide at all. It came
in through an NBC group: one member (Recording off) listed the game, the five with Recording on
showed other programs, and the guideless member was kept as a copy that could not be ruled out.
Nothing on the page said how it got there, and nothing said why a 720p channel led a tie of health
scores.

Made-up league and teams; a throwaway temp SQLite database.

  python3 -m unittest tests.test_game_channel_reasons
"""
import os
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.game_rig import GameCase  # noqa: E402
from tests.support.seed import make_channel_test, make_epg_entry, make_group  # noqa: E402

from app import db, recorder  # noqa: E402


class _Reasons(GameCase):

    def listed(self):
        db.session.expire_all()
        return recorder.event_failover_channels(self.event, now=self.now)

    def shows_other(self, ch):
        make_epg_entry(ch, title="Happy's Place", start_time=self.lead_start - timedelta(minutes=5),
                       duration_minutes=60)
        db.session.commit()


class GuidelessMemberTests(_Reasons):

    def test_a_guideless_member_is_left_out_when_every_member_with_recording_on_shows_something_else(self):
        boise = self.channel('NBC 7 Boise', 50)
        locals_ = [self.channel(f'NBC {n}', 90) for n in (2, 4)]
        stray = self.channel('NBA TEAM 76ERS', 95)
        make_group('NBC', members=[boise, *locals_, stray], disabled={boise.id})
        self.lists(boise, self.lead_start)
        for ch in locals_:
            self.shows_other(ch)
        self.assertNotIn(stray.id, [c.id for c in self.listed().channels])

    def test_a_guideless_member_still_comes_after_a_member_listing_the_game(self):
        """A regional group with a member that lists the game keeps a guideless one, after it
        (dev/changelog/1690)."""
        here = self.channel('NBC 2', 40)
        elsewhere = self.channel('NBC 4', 90)
        blind = self.channel('NBC 9', 99)
        make_group('NBC', members=[here, elsewhere, blind])
        self.lists(here, self.lead_start)
        self.shows_other(elsewhere)
        ids = [c.id for c in self.listed().channels]
        self.assertEqual(ids, [here.id, blind.id])


class WhyTests(_Reasons):

    def test_a_channel_on_the_picked_listing_says_so(self):
        a = self.channel('Sport 2', 80)
        self.lists(a, self.lead_start)
        found = self.listed()
        self.assertEqual(found.why[a.id], 'Its own guide lists it, on the listing Record picks.')

    def test_a_group_s_members_say_whether_their_own_guide_lists_it(self):
        lists_it = self.channel('CBS 4', 90)
        silent = self.channel('CBS 8', 80)
        make_group('CBS', members=[lists_it, silent])
        self.lists(lists_it, self.lead_start)
        found = self.listed()
        self.assertEqual(found.why[lists_it.id], 'In the merged channel "CBS", and its own guide lists it.')
        self.assertIn('In the merged channel "CBS", which lists it on another of its channels', found.why[silent.id])

    def test_a_tie_of_health_scores_says_the_guide_s_order_decided_it(self):
        first, second = self.channel('CBS Lincoln', 100), self.channel('CBS Santa Maria', 100)
        for ch in (first, second):
            make_channel_test(ch, all_null=False, status='COMPLETED', resolution='1920x1080', fps=59.94)
            self.lists(ch, self.lead_start)
        found = self.listed()
        self.assertIn('the same health score (100) as the channel after it', found.why[first.id])
        self.assertIn('the one your guide listed first goes first', found.why[first.id])
        self.assertNotIn('same health score', found.why[second.id])

    def test_a_channel_the_recording_quality_passes_over_says_so(self):
        self.t.sandbox_config({'sports_data': {'game_times': {'record_quality': 'highest_resolution'}}})
        small, big = self.channel('CBS 4', 100), self.channel('CBS 8', 90)
        for ch, res in ((small, '1280x720'), (big, '1920x1080')):
            make_channel_test(ch, all_null=False, status='COMPLETED', resolution=res, fps=59.94)
            self.lists(ch, self.lead_start)
        found = self.listed()
        self.assertIn("measured another format than 1920x1080 @ 60, the league's recording quality",
                      found.why[small.id])

    def test_the_list_and_the_check_page_carry_it(self):
        a = self.channel('Sport 2', 80)
        self.lists(a, self.lead_start)
        body = self.t.client.get(f'/api/sports/events/{self.event.id}/channels').get_json()
        self.assertEqual(body['channels'][0]['why'], 'Its own guide lists it, on the listing Record picks.')
        from app import game_check_view
        from app.config import load_config
        with self.t.app.test_request_context():
            page = game_check_view.rows(self.event, load_config(), self.now)
        self.assertEqual(page['rows'][0]['why'], 'Its own guide lists it, on the listing Record picks.')


if __name__ == '__main__':
    unittest.main()
