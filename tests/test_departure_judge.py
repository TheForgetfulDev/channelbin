"""The one judge a recording and an IPTV output play ask when they leave a dead feed
(app/stream_outcome.py judge_departure() and stream_played(), DESIGN-provider-streams.md 4.3,
dev/changelog/1894). Pure: no app, no database."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SCOPE_ACCOUNT, SCOPE_STREAM, SCOPE_UNCONFIRMED  # noqa: E402
from app.stream_outcome import judge_departure, stream_played  # noqa: E402


class JudgeDepartureTests(unittest.TestCase):

    def setUp(self):
        self.dead, self.left = set(), {}

    def test_the_streams_own_trouble_marks_it_dead(self):
        judged = judge_departure(self.dead, self.left, 7, 1, SCOPE_STREAM)
        self.assertEqual((judged.stream_scope, judged.confirmed), (SCOPE_STREAM, []))
        self.assertEqual(self.dead, {7})

    def test_the_accounts_trouble_concludes_nothing(self):
        judged = judge_departure(self.dead, self.left, 7, 1, SCOPE_ACCOUNT)
        self.assertEqual((judged.stream_scope, judged.confirmed), (None, []))
        self.assertEqual(self.dead, set())

    def test_one_unplaced_failure_concludes_nothing(self):
        judged = judge_departure(self.dead, self.left, 7, 1, SCOPE_UNCONFIRMED)
        self.assertEqual((judged.stream_scope, judged.confirmed), (None, []))
        self.assertEqual(self.dead, set())

    def test_a_second_on_another_account_says_the_stream_is_down(self):
        self.left[7] = [(1, 'first')]
        judged = judge_departure(self.dead, self.left, 7, 2, SCOPE_UNCONFIRMED)
        self.assertEqual((judged.stream_scope, judged.confirmed), (SCOPE_STREAM, [(1, 'first')]))
        self.assertEqual(self.dead, {7})
        self.assertNotIn(7, self.left)

    def test_a_second_on_the_same_account_proves_nothing(self):
        self.left[7] = [(1, 'first')]
        judged = judge_departure(self.dead, self.left, 7, 1, SCOPE_UNCONFIRMED)
        self.assertEqual(judged.stream_scope, None)
        self.assertEqual(self.dead, set())

    def test_a_stream_found_dead_stays_dead_but_the_accounts_trouble_keeps_its_scope(self):
        self.dead.add(7)
        self.assertEqual(judge_departure(self.dead, self.left, 7, 3, SCOPE_UNCONFIRMED).stream_scope,
                         SCOPE_STREAM)
        self.assertIsNone(judge_departure(self.dead, self.left, 7, 3, SCOPE_ACCOUNT).stream_scope)

    def test_an_unknown_scope_is_an_error_never_a_default(self):
        with self.assertRaises(ValueError):
            judge_departure(self.dead, self.left, 7, 1, 'maybe')
        self.dead.add(7)
        with self.assertRaises(ValueError):
            judge_departure(self.dead, self.left, 7, 1, 'maybe')


class StreamPlayedTests(unittest.TestCase):

    def test_playing_ends_the_dead_verdict_and_hands_back_the_other_accounts_failures(self):
        dead, left = {7}, {7: [(1, 'a'), (2, 'b')]}
        self.assertEqual(stream_played(dead, left, 7, 2), [(1, 'a')])
        self.assertEqual((dead, left), (set(), {}))

    def test_nothing_waiting_hands_back_nothing(self):
        dead, left = set(), {7: [(2, 'b')]}
        self.assertEqual(stream_played(dead, left, 7, 2), [])
        self.assertEqual(left, {7: [(2, 'b')]}, 'a failure on the account playing now stays unplaced')


if __name__ == '__main__':
    unittest.main()
