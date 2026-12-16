"""A game and a "this copy only" keep-off answer about it, for tests of where a recording or a
play of the game picks which account's row carries it (dev/changelog/2045).

Shared by tests/test_kept_off_carriers.py, tests/test_recording_stream_copies.py,
tests/test_group_stream_copies.py and tests/test_auto_rules_sports.py. Made-up league and game.
"""
from datetime import datetime

from app import channel_avoids, db
from app.database import (SPORTS_AIRING_FIRST, SPORTS_MATCH_STRONG, RecordingSports, SportsEvent,
                          SportsLeague)


def league_and_game(tsdb_id=8801, sport='Motorsport'):
    """(league, game): a league of `sport` and one game of it starting now."""
    league = SportsLeague(tsdb_id=tsdb_id + 1000, name=f'Pretend League {tsdb_id}', sport=sport,
                          match_terms='[]')
    db.session.add(league)
    db.session.flush()
    start = datetime.utcnow().replace(microsecond=0)
    event = SportsEvent(tsdb_id=tsdb_id, league_id=league.id, name=f'Pretend Final {tsdb_id}',
                        start_at=start, local_date=start.date())
    db.session.add(event)
    db.session.commit()
    return league, event


def of_game(recording_id, event):
    """Make a recording one of `event`, the way a recording made from a channel's name is
    known: by its sports snapshot."""
    db.session.add(RecordingSports(
        recording_id=recording_id, tsdb_event_id=event.tsdb_id, league_name='Pretend League',
        event_name=event.name, strength=SPORTS_MATCH_STRONG, airing=SPORTS_AIRING_FIRST,
        reason='Named on the channel.'))
    db.session.commit()


def keep_off(event, *channels, scope=channel_avoids.AVOID_GAME, **target):
    """A "this copy only" answer keeping each of `channels` off `event`, or off what `scope`
    and `target` name (league_id=, sport=, or nothing for every game)."""
    if scope == channel_avoids.AVOID_GAME:
        target = {'event_id': event.id}
    for ch in channels:
        channel_avoids.keep([ch.id], scope, channel_avoids.REACH_ONE, channel_avoids.REASON_PICTURE,
                            '', channel_avoids.SOURCE_REMOVE, **target)
    db.session.commit()
