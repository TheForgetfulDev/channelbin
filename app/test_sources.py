"""What ran a health check test, in words and with a link: the one home for every page that says
where a result came from (dev/changelog/2279) - a merged channel's rows and Activity, a game's
check page, a channel's History and Test history, and a channel collection's rows.

A result belongs to the channel whichever check ran it, so a page that shows one its own check did
not run names what did. A test is a health check's (`job_id`), a game's (`game_check_event_id`), the
check before a recording (`pre_check_recording_id`), or one with none of the three, which its
`run_kind` tells apart: Test now, an account's check, or a health check deleted since. A row from
before `run_kind` was stored has only "a test on its own" to say.
"""
from . import db
from .database import OnDemandTestJob, Recording, SportsEvent
from .tz_utils import format_local

CHECK = 'check'
GAME = 'game'
PRE_CHECK = 'pre_check'
ALONE = 'alone'

# ChannelTest.run_kind: channel_tester.RunState.run_kind as it was while the test ran.
_ALONE_WORDS = {
    'one_off': ('From Test now', 'Test now on this channel', 'Test now'),
    'stream_check': ("From an account's check", "an account's check of its streams", "an account's check of its streams"),
    'job': ('From a deleted check', 'a health check deleted since', 'a health check deleted since'),
    'game_check': ("From a game's check", "a game's health check", "a game's health check"),
    'pre_check': ('From a pre-check', "a recording's pre-check", 'the check before a recording'),
}


def kind_of(t) -> str:
    """Which of the four a test is. A recording's own check of its game is the game's check,
    ahead of the recording it was stamped for."""
    if t.job_id is not None:
        return CHECK
    if t.game_check_event_id is not None:
        return GAME
    if t.pre_check_recording_id is not None:
        return PRE_CHECK
    return ALONE


def _job_by(job, name: str) -> str:
    from . import check_owner
    owner = check_owner.kind(job)
    if owner == check_owner.OWNER_GUIDE:
        return "the TV Guide's health check"
    if owner == check_owner.OWNER_GROUP:
        return f'the health check of merged channel "{name}"'
    if owner == check_owner.OWNER_COLLECTION:
        return f'the health check of channel collection "{name}"'
    if owner == check_owner.OWNER_NONE:
        return f'the health check "{job.name}"'
    raise ValueError(f'unknown check owner {owner!r}')


def sources(tests) -> dict:
    """{test id: {...}} for `tests`: `kind`, `label` ("From Hockey check", a row's short line),
    `who` (to follow "came from"), `by` (to follow "Tested by"), `url`, the path of the page
    the rest of that run is on (None when it has none; a path and not a url_for(), as
    check_owner.page() is), `job_name`, `game_name` and `tested_at`. A fixed
    number of queries, whatever the count."""
    from .check_owner import names_by_job, page
    from .sports_data import event_game_name
    tests = [t for t in tests if t is not None]
    ids = {key: {getattr(t, key) for t in tests} - {None}
           for key in ('job_id', 'game_check_event_id', 'pre_check_recording_id')}
    jobs = {j.id: j for j in OnDemandTestJob.query.filter(OnDemandTestJob.id.in_(ids['job_id']))} if ids['job_id'] else {}
    owners = names_by_job(jobs.values())
    games = ({e.id: event_game_name(e) for e in SportsEvent.query.filter(SportsEvent.id.in_(ids['game_check_event_id']))}
             if ids['game_check_event_id'] else {})
    recs = (dict(db.session.query(Recording.id, Recording.name)
                 .filter(Recording.id.in_(ids['pre_check_recording_id'])).all()) if ids['pre_check_recording_id'] else {})
    said = {}    # by what ran it, so a check's thousand tests build its words once

    def words(kind, t):
        url = None
        if kind == CHECK:
            job = jobs.get(t.job_id)
            if job is None:
                return 'From another check', 'another health check', 'a health check deleted since', None
            return f'From {job.name}', f'the "{job.name}" health check', _job_by(job, owners.get(job.id) or job.name), page(job)
        if kind == GAME:
            game = games.get(t.game_check_event_id)
            if game is None:
                return (*_ALONE_WORDS['game_check'], None)
            url = f'/sports/events/{t.game_check_event_id}/check'
            return f'From the check of {game}', f'the health check of {game}', f'the health check of {game}', url
        if kind == PRE_CHECK:
            name = recs.get(t.pre_check_recording_id)
            if name is None:
                return (*_ALONE_WORDS['pre_check'], None)
            url = f'/recordings/{t.pre_check_recording_id}'
            return 'From a pre-check', f'the pre-check of recording "{name}"', f'the check before recording "{name}"', url
        if t.run_kind in _ALONE_WORDS:
            return (*_ALONE_WORDS[t.run_kind], None)
        return ('From a test on its own',
                "a test run on its own (Test now, an account's check, or a game's health check from before "
                'checks named their game)',
                "a test on its own: Test now, an account's check, or a game's", None)

    out = {}
    for t in tests:
        kind = kind_of(t)
        key = (kind, t.job_id, t.game_check_event_id, t.pre_check_recording_id, t.run_kind)
        if key not in said:
            said[key] = words(kind, t)
        label, who, by, url = said[key]
        out[t.id] = {
            'kind': kind, 'label': label, 'who': who, 'by': by, 'url': url,
            'job_name': jobs[t.job_id].name if t.job_id in jobs else None,
            'game_name': games.get(t.game_check_event_id) if kind == GAME else None,
            'tested_at': format_local(t.test_started_at, 'monthday_time', none_value=None),
        }
    return out


def foreign(latest: dict, is_own) -> dict:
    """{channel id: sources() entry} for each test of `latest` ({channel id: test or None}) that
    `is_own(test)` says the page's own check did not run."""
    theirs = {cid: t for cid, t in latest.items() if t is not None and not is_own(t)}
    named = sources(theirs.values())
    return {cid: named[t.id] for cid, t in theirs.items()}
