"""A recording and an IPTV output play of the same feed judge it with the same live checks
(CLAUDE.md, "Recordings and plays judge a stream the same way"; dev/changelog/1799).

LIVE_CHECKS is the list of what can be wrong with a feed while it is being read, the way the
recording's watchdog ends a segment for it, and the way the relay leaves a channel for it. The
tests read both files and fail when either reader learns a way to give up on a feed that has no
row here - so a check added to one side is either added to the other in the same change, or
given a row saying in plain words why the play has none. dev/docs/DESIGN-output-feed.md keeps the
same table for a person to read.

The guard is about the live checks only. What a recording can judge after the fact, from the
finished file (the join's fast-delivery findings, the format probe), has no live counterpart by
nature and is not listed.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.database as database  # noqa: E402
import app.output_feed as feed  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# (what is wrong with the feed, the recording's segment exit_reason or excluded_reason,
#  the play's REASON_* name, or None with why the play has no counterpart yet)
LIVE_CHECKS = (
    ('nothing arrives for watchdog.stall_timeout_seconds',
     'STALL_KILLED', 'REASON_NO_DATA', None),
    ('ffmpeg exits on its own',
     'PROCESS_EXITED', 'REASON_FFMPEG_EXITED', None),
    ('a new connection sends nothing in time',
     'RESTART_NO_DATA', 'REASON_CONNECT_TIMEOUT', None),
    ('too little of the program arrives to keep up (a trickle)',
     database.SEGMENT_EXIT_SLOW_DELIVERY, 'REASON_TOO_SLOW', None),
    ('the same stretch arrives again on every reconnect (a frozen feed)',
     database.SEGMENT_EXIT_REPLAY_LOOP, 'REASON_REPLAYING', None),
    ('the program arrives faster than real time (a provider re-serving its buffer, with no reconnect)',
     'FAST_DELIVERY_KILLED', 'REASON_TOO_FAST', None),
    ('the video stops while the sound keeps flowing',
     database.SEGMENT_EXIT_VIDEO_STOPPED, 'REASON_VIDEO_STOPPED', None),
    ('a channel sends sound and no picture at all, to a recording or play that has had one or is of a game',
     database.SEGMENT_EXIT_VIDEO_STOPPED, 'REASON_NO_PICTURE', None),
    ('the provider sends its "channel offline" clip in place of the channel',
     database.SEGMENT_EXCLUDED_PLACEHOLDER, 'REASON_PLACEHOLDER', None),
)

# Segment ends the watchdog writes that are not a verdict on the feed: a person moved the
# recording, or a failover abandoned the segment it was leaving (its verdict is written by the
# check that moved it).
NOT_A_FEED_VERDICT = {
    'ERROR': 'a failover abandoned the segment it was leaving',
    'CHANNEL_SWITCHED': 'a person switched the recording to another channel',
    'ACCOUNT_BLOCKED': 'a person blocked the account the segment was on',
}

# Both spellings: `exit_reason = X` and `exit_reason=X` as a keyword argument.
_EXIT_ASSIGN = re.compile(r"\b(?:exit_reason|excluded_reason)\s*=\s*('?)([A-Z][A-Z_]+)\1")
# A reason the reaper leaves a channel by: passed to _member_died() itself, or returned as a
# `return REASON_X, detail` pair, which in output_feed.py only _live_verdict() does - the
# (reason, detail) the reaper hands to _member_died().
_MEMBER_DIED = re.compile(r'_member_died\(session, (REASON_[A-Z_]+)|^\s+return (REASON_[A-Z_]+), ', re.M)


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


class StreamCheckParityTests(unittest.TestCase):

    def test_every_way_the_watchdog_gives_up_on_a_feed_has_a_row(self):
        found = set()
        for quoted, name in _EXIT_ASSIGN.findall(_read('app/watchdog.py')):
            found.add(name if quoted else getattr(database, name))
        found -= set(NOT_A_FEED_VERDICT)
        listed = {row[1] for row in LIVE_CHECKS}
        self.assertEqual(found - listed, set(),
                         'a live check on recordings with no row in LIVE_CHECKS: add its IPTV '
                         'output counterpart in the same change, or a row saying why there is none')
        self.assertEqual(listed - found, set(), 'a row names a segment end the watchdog never writes')

    def test_every_way_a_play_leaves_a_channel_has_a_row(self):
        found = {a or b for a, b in _MEMBER_DIED.findall(_read('app/output_feed.py'))}
        listed = {row[2] for row in LIVE_CHECKS if row[2] is not None}
        self.assertEqual(found - listed, set(),
                         'a play leaves a channel for a reason with no row in LIVE_CHECKS: add the '
                         'recording\'s counterpart in the same change')
        self.assertEqual(listed - found, set(), 'a row names a reason the relay never leaves by')
        for name in listed:
            self.assertIn(getattr(feed, name), feed.REASON_TEXT, name)

    def test_both_readers_judge_a_departure_with_the_one_judge(self):
        """Whose fact a dead feed was, and when a copy on another account is worth asking, is
        decided once for a recording and a play (stream_outcome.judge_departure() and
        stream_played(), dev/changelog/1894): a second spelling in either reader is the
        defect."""
        for rel in ('app/recorder.py', 'app/output_feed.py'):
            text = _read(rel)
            for name in ('judge_departure', 'stream_played', 'departure_scope'):
                # The bare call, never a reader's own helper that merely ends in the same name.
                self.assertRegex(text, rf'(?<![\w.]){name}\(',
                                 f'{rel} must judge a departure through stream_outcome.{name}()')
                self.assertRegex(text, rf'from \.stream_outcome import [^\n]*\b{name}\b')
            # Reading which accounts already failed a stream is the judge's alone.
            for own in ('unconfirmed_left.get(', 'unconfirmed_left['):
                self.assertNotIn(own, text,
                                 f'{rel} reads its memory of unplaced failures itself; ask the judge')

    def test_a_play_reading_a_recordings_file_runs_no_live_check_of_its_own(self):
        """The stated case (dev/docs/DESIGN-shared-connection.md 8.2): a connection that reads
        a recording's segment file is being fed a stream the recorder is already judging with
        every check in LIVE_CHECKS, so the recorder's verdict acts and the relay only follows
        what the recorder did. Its turn in the reaper is one function, which must never learn
        a live check, and the reasons a play leaves a recording by are not verdicts on a feed:
        nothing here scores the channel a second time."""
        text = _read('app/output_feed.py')
        turn = text[text.index('def _check_ride('):text.index('def _next_segment(')]
        for judge in ('_live_verdict(', '_member_died(', '_placeholder_verdict(', '_judge_arrival(',
                      'SlowDeliveryCheck', 'FastDeliveryCheck', 'VideoArrivalMonitor',
                      'read_capture_', '.poll('):
            self.assertNotIn(judge, turn, f'a ride\'s turn reaches {judge}: the recorder judges that stream')
        # Nor does anything else a ride is made of ask the recorder's process or judge its feed.
        whole = text[text.index('# \u2500\u2500 Riding a recording'):text.index('def _take_seat(')]
        for judge in ('_live_verdict(', '_member_died(', '.poll(', '.wait(timeout', 'terminate_or_kill('):
            self.assertNotIn(judge, whole, f'the ride reaches {judge}')
        # And _check() hands a riding connection to that turn before any check of its own.
        check = text[text.index('def _check(session'):text.index('def _live_verdict(')]
        self.assertLess(check.index('_check_ride(session, now)'), check.index('proc.poll()'))
        listed = {getattr(feed, row[2]) for row in LIVE_CHECKS if row[2] is not None}
        self.assertEqual(set(feed.RIDE_ENDS) & (listed | set(feed.FEED_VERDICTS)), set())
        for reason in feed.RIDE_ENDS:
            self.assertIn(reason, feed.UNCREDITED_ENDS)
            self.assertIn(reason, feed.REASON_TEXT)

    def test_a_row_without_a_play_reason_says_why(self):
        for what, _rec, play, why in LIVE_CHECKS:
            self.assertTrue(play or why, f'"{what}" needs its IPTV output reason or why it has none')
            self.assertFalse(play and why, f'"{what}" has a play reason, so it needs no excuse')


if __name__ == '__main__':
    unittest.main()
