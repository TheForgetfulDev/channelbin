"""Moving a live IPTV output play off the channel it is on, at a person's word: what the
stop-using dialog offers for it and what its answer does.

One implementation for everything that asks: Watching now's "Problem with this channel?"
(app/routes/iptv_output.py) and a paired TV's Move panel (app/routes/player_api.py), so the
website and the TV cannot give different answers or keep an answer differently
(dev/changelog/1675, 1889, 2018, 2292). Each function returns `(body, status)`: a body with an
`error` key when nothing was done, else what the caller sends back in its own JSON shape.
"""
import logging

from . import db, output_feed
from .database import Account
from .fmt_utils import counted, join_labels, lower_first

log = logging.getLogger(__name__)


def options(session) -> tuple:
    """What the stop-using dialog needs to move `session` (static/js/avoid-channel.js): the
    play's game, if it plays one, the channel it is on as a provider stream with every
    account's copy, the play's account, the reasons it offers, the answers for
    how far (`keeps`, channel_avoids.keep_options(), dev/changelog/2302) and the one it starts on
    (`keep_default`, channel_avoids.default_keep(), dev/changelog/2296), and the
    channel it is opened on (`channel_id`). `session` is
    None for a play no longer held."""
    from . import channel_avoids
    from .database import SportsEvent
    if session is None or not session.live:
        return {'error': 'That play has already ended.'}, 404
    offer = output_feed.move_offer(session)
    if offer != output_feed.MOVE_OFFERED:
        return {'error': session.to_dict().get('move_why') or 'That play cannot be moved.'}, 409
    event = db.session.get(SportsEvent, session.event_id) if session.event_id is not None else None
    account = db.session.get(Account, session.account_id) if session.account_id is not None else None
    streams = channel_avoids.streams_of([session.channel_id]) if session.channel_id is not None else []
    if not streams:
        return {'error': 'The channel it plays is no longer stored.'}, 404
    game = channel_avoids.game_context(event) if event is not None else None
    return {'game': game,
            'streams': streams,
            'play_account': {'id': session.account_id, 'name': account.name if account else ''},
            'reasons': channel_avoids.reason_options(event is not None),
            'keeps': channel_avoids.keep_options(channel_avoids.MODE_MOVE, game),
            'keep_default': channel_avoids.default_keep(event is not None),
            # The channel the dialog is opened on, for move's `channel_id`: a play that moved by
            # itself meanwhile is then not moved off a channel nobody judged.
            'channel_id': session.channel_id, 'channel': session.channel_name}, 200


def kept_said(kept, whole: bool = True) -> str:
    """The sentence the stop-using dialog's toast says for what channel_avoids.keep_off_channel()
    kept: the live Move's and a finished play's alike (dev/changelog/2018). Which other copies there
    are is the owner's to know, so `whole` False leaves them out, as `move-options` does."""
    from . import channel_avoids
    name = f'"{kept.name}"'
    copies = ''
    if kept.copies_marked and whole:
        copies = (f' {counted(kept.copies_marked, "other copy", "other copies")} of its stream '
                  f'{"was" if kept.copies_marked == 1 else "were"} given the same.')
    if kept.outcome == channel_avoids.KEPT_OFF:
        # A game's name keeps its casing; "Every NHL game" drops only its first letter.
        off = kept.kept_off if kept.choice == channel_avoids.AVOID_GAME else lower_first(kept.kept_off)
        return f'{name} is kept off {off}.'
    if kept.outcome == channel_avoids.KEPT_ADJUSTED:
        return (f'{name} now has a score adjustment of {channel_avoids.LAST_ADJUSTMENT}, so a '
                f'merged channel, a game or a recording tries it last, until you set it back on its channel '
                f'page.{copies}')
    if kept.outcome == channel_avoids.KEPT_ALREADY:
        return f'{name} already had a score adjustment of {channel_avoids.LAST_ADJUSTMENT}.'
    if kept.outcome == channel_avoids.KEPT_HIDDEN:
        said = f'{name} is hidden, and listed with your hidden channels.{copies}'
        if kept.deferred and whole:
            names = join_labels([f'"{n}"' for n in kept.deferred])
            said += (f' {names} {"stays" if len(kept.deferred) == 1 else "stay"} visible while in the TV '
                     f'Guide or a merged channel.')
        return said
    raise ValueError(f'Unknown kept outcome "{kept.outcome}"')


def keep_answer(choice, channel_id, data, source, event_id, where):
    """Keep the dialog's answer in its own unit (channel_avoids.keep_off_channel()). Returns
    (Kept, None), or (None, (error body, status)) when nothing could be kept: the dialog stays
    open with the error in it, and nothing else is asked."""
    from sqlalchemy.exc import SQLAlchemyError
    from . import channel_avoids
    try:
        return channel_avoids.keep_off_channel(choice, channel_id, data.get('reach'), data.get('reason'),
                                               data.get('note'), source, event_id=event_id, where=where), None
    except channel_avoids.AvoidRefused as exc:
        return None, ({'error': exc.message}, exc.status)
    except SQLAlchemyError:
        db.session.rollback()
        log.exception('Channel %d: a stop-using answer could not be written', channel_id)
        return None, ({'error': 'What you chose could not be saved, so nothing changed. Try again '
                                'in a moment.'}, 503)


def requested_channel(data, default):
    """The `channel_id` the dialog was opened on, or `default` when none was sent; None when the
    value is not a whole number."""
    raw = data.get('channel_id', default)
    if isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _move_reason(source: str) -> str:
    """The REASON_* a play's move is kept under, for who asked (channel_avoids.MOVE_SOURCES)."""
    from . import channel_avoids
    if source == channel_avoids.SOURCE_MOVE:
        return output_feed.REASON_MOVED_BY_HAND
    if source == channel_avoids.SOURCE_TV:
        return output_feed.REASON_MOVED_BY_TV
    raise ValueError(f'"{source}" does not move a play')


def _moved_to(done, whole: bool) -> str:
    """Where a move went, for its toast and the TV's line: two copies under one name are told
    apart by the account, which only an asker told whole sentences is told (dev/changelog/2302)."""
    if done.from_name != done.to_name:
        return f'Moved to "{done.to_name}".'
    if whole and done.to_account and done.to_account != done.from_account:
        return f'Moved to "{done.to_name}" on {done.to_account}.'
    return f'Moved to another copy of "{done.to_name}".'


def move(session, data: dict, where: str, source: str, whole: bool = True) -> tuple:
    """Move `session` with the stop-using dialog's answer (output_feed.move_by_hand,
    dev/changelog/1675, 1889): `keep` (channel_avoids.KEEPS), `reach`, `reason`, `note`, and
    `channel_id`, the channel the dialog was opened on. `where` is where the person asked from,
    as a kept answer's own text says it ("Watching now", a TV's name), and `source` which of
    channel_avoids.MOVE_SOURCES that is. `session` is None for a
    play no longer held. `whole` is whether the asker is told a refusal's whole sentence, which
    is written for the owner: False (a TV on a login without full_refusals) gets its kind only.

    The answer is kept FIRST, in its own unit, and only then is the play asked to move
    (dev/changelog/2018), so a move that is refused, ends the play or finds the play already
    gone never loses it. An answer that cannot be kept is an error and nothing moves: the dialog
    stays open with it. Once it is kept the reply is a success whatever came of the move, with
    `moved` and a `message` saying both; Just this play keeps nothing, so a refused move is an
    error as it always was."""
    from . import channel_avoids
    if session is None:
        if data.get('keep') in (None, channel_avoids.KEEP_PLAY):
            return {'error': 'That play has already ended.'}, 404
        return {'error': 'That play has already ended and is no longer held here, so nothing was '
                         'saved. Say what is wrong with the channel from the play\'s line under Recent plays.'}, 404
    offer = output_feed.move_offer(session) if session.live else output_feed.MOVE_NO_CHANNEL
    if offer in (output_feed.MOVE_NOWHERE, output_feed.MOVE_TWO_PICTURES):
        # Never offered the dialog: nothing it could have asked is kept.
        return {'error': session.to_dict().get('move_why') or 'That play cannot be moved.'}, 409
    channel_id = requested_channel(data, session.channel_id)
    if channel_id is None and 'channel_id' not in data:
        return {'error': 'That play is not on a channel right now.'}, 409
    played = output_feed.played_channels(session)
    if channel_id is None or channel_id not in played:
        return {'error': 'That play was not on that channel.'}, 409
    # The game that channel played: a sports play that moved on to the next game by itself keeps
    # a channel it left off the game it carried, never the one playing now.
    event_id = played[channel_id]
    choice = data.get('keep')
    answer = output_feed.MoveAnswer(choice, data.get('reach'), data.get('reason'), data.get('note'))
    try:
        answer.note = channel_avoids.check(choice, answer.reach, answer.reason, answer.note,
                                           source, event_id is not None)
    except channel_avoids.AvoidRefused as exc:
        return {'error': exc.message}, exc.status
    kept = None
    if choice != channel_avoids.KEEP_PLAY:
        kept, failed = keep_answer(choice, channel_id, data, source, event_id, where)
        if failed:
            return failed
    saved = kept_said(kept, whole) if kept else ''

    def kept_but(why):
        log.info('IPTV output: play %s kept channel %d off (%s, %s, %s) but did not move: %s',
                 session.id, channel_id, choice, answer.reach, answer.reason, why)
        return {'moved': False, 'kept': kept.outcome, 'warning': True, 'message': f'{saved} {why}'}, 200

    if channel_id != session.channel_id:
        # Judged on a channel the play has since left by itself: nothing to move off.
        why = output_feed.moved_off_text(session.channel_name)
        if kept is None:
            return {'error': why}, 409
        return kept_but(why)
    try:
        done = output_feed.move_by_hand(session.id, answer, expect_channel=channel_id,
                                        reason=_move_reason(source))
    except output_feed.FeedRefused as exc:
        why_not = exc.message if whole else exc.short_message
        if kept is None:
            return {'error': why_not}, exc.status
        return kept_but(f'It could not move: {why_not}')
    if done.outcome in (output_feed.MOVE_ENDED, output_feed.MOVE_TO_CARD):
        if done.outcome == output_feed.MOVE_ENDED:
            why = ' '.join(x for x in (session.reason_text(), session.detail if whole else '') if x)
            said = f'Nothing else would start, so the play ended. {why}'.strip()
        else:
            said = 'Nothing else would start, so it is showing its card. It tries again by itself.'
        if kept is None:
            return {'error': said}, 409
        return kept_but(said)
    if done.outcome != output_feed.MOVE_MOVED:
        raise ValueError(f'Unknown move outcome "{done.outcome}"')
    left = f'"{done.from_name}"'
    said = saved or f'Nothing else changes: {left} is still used everywhere else.'
    log.info('IPTV output: play %s moved by hand from %s to "%s", asked from %s (%s, %s, %s; %d other '
             'copies marked)', session.id, left, done.to_name, where, choice, answer.reach, answer.reason,
             kept.copies_marked if kept else 0)
    return {'moved': True, 'moved_to': done.to_name, 'left': done.from_name,
            'left_channel_id': done.from_id, 'kept': kept.outcome if kept else None,
            'warning': False, 'message': f'{_moved_to(done, whole)} {said}'}, 200
