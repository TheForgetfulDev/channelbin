"""Which already checked channels a health check over a list leaves out: the one home of the
choice, its words and its test, for a health check profile (HealthCheckProfile.skip_checked), a
person's check of a game (game_check.Plan.skip_checked) and a league's or team's automatic one
(game_auto_check).

One choice with three answers: None skips nothing, a whole number N skips a channel whose latest
finished check ended in the last N hours, and SKIP_EVER one that has a finished check at all. It
is one value and never two switches, so "lately" and "ever" cannot both be on. A finished check
passed or failed, and a check of another account's copy of the channel's stream that was about
the stream counts (test_lookup).

A check of channels somebody named (Test now on a channel's page, Test selected, a new check's
first run, the check before a recording) never skips: it asks about those channels. A check's own
Test now button runs its whole list, so it does.
"""
from datetime import datetime, timedelta

from .fmt_utils import counted
from .json_numbers import is_whole

SKIP_EVER = 'ever'

#: What the hours start on in a dialog.
HOURS_DEFAULT = 24
#: The most hours a choice may name. Past about 17 million, taking them from now is a date
#: before year 1 and raised in every check that read the choice.
HOURS_MAX = 24 * 3660


def parse(raw) -> tuple:
    """(the answer, None) for a choice as a request, config.yaml or a form holds it, or (None, why)
    when it is not one. None is a real answer: skip nothing."""
    if raw is None or raw == SKIP_EVER:
        return raw, None
    if not is_whole(raw) or raw < 1:
        return None, 'The hours to skip channels checked in must be a whole number of 1 or more.'
    if raw > HOURS_MAX:
        return None, (f'The hours to skip channels checked in go up to {HOURS_MAX} (ten years). '
                      'To skip every channel that was ever checked, choose that instead.')
    return raw, None


def which(skip) -> str:
    """The channels it leaves out, to follow "channels": "checked in the last 24 hours"."""
    return 'that were ever checked' if skip == SKIP_EVER else f'checked in the last {counted(skip, "hour")}'


def was(skip) -> str:
    """What is true of one of them, to follow its name: "was checked in the last 24 hours"."""
    return 'was checked before' if skip == SKIP_EVER else f'was checked in the last {counted(skip, "hour")}'


def last_checked(channel_ids) -> dict:
    """{channel id: when its latest finished check ended}. A channel never checked has no key.
    A fixed number of grouped queries."""
    from .test_lookup import latest_finished_tests_by_channel
    return {cid: t.test_ended_at for cid, t in latest_finished_tests_by_channel(channel_ids).items()}


def skipped_ids(channel_ids, skip, now: datetime, ended=None) -> set:
    """The ids of `channel_ids` that `skip` leaves out at `now`. `ended` is last_checked()'s
    answer when the caller has read it already."""
    if skip is None:
        return set()
    if ended is None:
        ended = last_checked(channel_ids)
    if skip == SKIP_EVER:
        return {cid for cid in channel_ids if cid in ended}
    since = now - timedelta(hours=skip)
    return {cid for cid in channel_ids if ended.get(cid) is not None and ended[cid] >= since}
