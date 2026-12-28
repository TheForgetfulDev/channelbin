"""Moving a live IPTV output play off the channel it is on, at a person's word: what the
stop-using dialog offers for it and what its answer does.

One implementation for everything that asks: Watching now's "Problem with this channel?"
(app/routes/iptv_output.py) and a paired TV's Move panel (app/routes/player_api.py), so the
website and the TV cannot give different answers or keep an answer differently
(dev/changelog/1675, 1889, 2018, 2292). Each function returns `(body, status)`: a body with an
`error` key when nothing was done, else what the caller sends back in its own JSON shape.
"""
import logging
from dataclasses import dataclass

from . import db, output_feed
from .database import GUEST_MOVE_CHOOSE, GUEST_MOVE_OFF, GUEST_MOVE_SET, Account
from .fmt_utils import counted, join_labels, lower_first

log = logging.getLogger(__name__)


#: What a TV that may not move a play is told, where the offer would be and when it asks anyway.
NOT_ALLOWED_TEXT = 'This TV is not set up to switch a play to another channel'


@dataclass(frozen=True)
class MoveRule:
    """What whoever asks may do about a channel with something wrong: `how` is one of
    database.GUEST_MOVES, and `keep` the owner's answer when that is GUEST_MOVE_SET."""
    how: str = GUEST_MOVE_CHOOSE
    keep: str = ''
    # Whether a move takes everyone on the same provider connection along: the owner's does, and
    # a guest's moves the guest alone (DESIGN-shared-connection.md 6).
    takes_others: bool = False


#: The owner's: the website, and a TV on a login that is not a guest's.
OWNER_RULE = MoveRule(takes_others=True)


def move_rule(login) -> MoveRule:
    """The rule for a TV on `login` (output_feed.FeedLogin), read from the login at every ask, so
    a change holds from the next press, on a play already running too (dev/changelog/2322)."""
    if not login.is_guest:
        return OWNER_RULE
    return MoveRule(login.guest_move, login.guest_move_keep)


def may_move(rule: MoveRule) -> bool:
    if rule.how == GUEST_MOVE_OFF:
        return False
    if rule.how in (GUEST_MOVE_SET, GUEST_MOVE_CHOOSE):
        return True
    raise ValueError(f'Unknown guest move "{rule.how}"')


def _set_keep(keep: str, keeps: list, game) -> str:
    """The owner's answer for a guest, for a play of `game` (channel_avoids.game_context(), or
    None): `keep` when the dialog would offer it (`keeps`), else the answer a move starts on. So a
    game, league or sport answer is just this play for a play that is of no game."""
    from . import channel_avoids
    return keep if any(k['code'] == keep for k in keeps) else channel_avoids.default_keep(game is not None)


def others_along(session) -> list:
    """The other people on `session`'s connection, for the dialog's "Move the others too": who each
    is, what it asked for, and whether it `stays` because its channel has no other one to go to.
    For the owner's website only, never a TV: no login is told who else is watching."""
    from .config import load_config
    from .output_feed_view import play_names
    others = output_feed.others_on(session)
    names, _games = play_names(load_config(), [{'feed_id': s.feed_id} for s in others])
    return [{'who': output_feed.viewer_words(s), 'name': names.get(s.feed_id, {}).get('name') or s.label,
             'stays': output_feed.move_offer(s) != output_feed.MOVE_OFFERED}
            for s in others]


def options(session, rule: MoveRule = OWNER_RULE) -> tuple:
    """What the stop-using dialog needs to move `session` (static/js/avoid-channel.js): the
    play's game, if it plays one, the channel it is on as a provider stream with every
    account's copy, the play's account, the reasons it offers, the answers for
    how far (`keeps`, channel_avoids.keep_options(), dev/changelog/2302) and the one it starts on
    (`keep_default`, channel_avoids.default_keep(), dev/changelog/2296), and the
    channel it is opened on (`channel_id`). `session` is
    None for a play no longer held. `rule` is what whoever asks may do: with an answer set for
    them, `keeps` holds that one alone and `keep_fixed` is True."""
    from . import channel_avoids, channel_likeness
    from .database import SportsEvent
    if session is None or not session.live:
        return {'error': 'That play has already ended.'}, 404
    if not may_move(rule):
        return {'error': f'{NOT_ALLOWED_TEXT}.'}, 403
    offer = output_feed.move_offer(session)
    if offer != output_feed.MOVE_OFFERED:
        return {'error': session.to_dict().get('move_why') or 'That play cannot be moved.'}, 409
    event = db.session.get(SportsEvent, session.event_id) if session.event_id is not None else None
    account = db.session.get(Account, session.account_id) if session.account_id is not None else None
    streams = channel_avoids.streams_of([session.channel_id]) if session.channel_id is not None else []
    if not streams:
        return {'error': 'The channel it plays is no longer stored.'}, 404
    game = channel_avoids.game_context(event) if event is not None else None
    keeps = channel_avoids.keep_options(channel_avoids.MODE_MOVE, game)
    keep_default = channel_avoids.default_keep(game is not None)
    fixed = rule.how == GUEST_MOVE_SET
    if fixed:
        keep_default = _set_keep(rule.keep, keeps, game)
        keeps = [k for k in keeps if k['code'] == keep_default]
    return {'game': game,
            'streams': streams,
            'play_account': {'id': session.account_id, 'name': account.name if account else ''},
            'reasons': channel_avoids.reason_options(event is not None),
            'keeps': keeps, 'keep_default': keep_default, 'keep_fixed': fixed,
            # Whether it can put the channels like this one back too (app/channel_likeness.py).
            'like_offered': channel_likeness.offered(event.id if event is not None else None,
                                                     [session.channel_id]),
            # The channel the dialog is opened on, for move's `channel_id`: a play that moved by
            # itself meanwhile is then not moved off a channel nobody judged.
            'channel_id': session.channel_id, 'channel': session.channel_name}, 200


#: Said after an answer that also put the channels like it back (app/channel_likeness.py).
LIKE_SAID = "Channels like it are tried after the others."


def like_too(data: dict, event_id, channel_ids):
    """Whether an answer also puts the channels like these after its game's others: `like` in the
    body, which the dialog's switch sends, else the setting (a TV sends nothing). None when that is
    not offered, so nothing already marked is touched."""
    from . import channel_likeness
    return data.get('like') is not False if channel_likeness.offered(event_id, channel_ids) else None


def kept_said(kept, whole: bool = True) -> str:
    """The sentence the stop-using dialog's toast says for what channel_avoids.keep_off_channel()
    kept: the live Move's and a finished play's alike (dev/changelog/2018). Which other copies there
    are is the owner's to know, so `whole` False leaves them out, as `move-options` does."""
    said = _kept_words(kept, whole)
    return f'{said} {LIKE_SAID}' if kept.liked else said


def _kept_words(kept, whole: bool) -> str:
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
                                               data.get('note'), source, event_id=event_id, where=where,
                                               like=like_too(data, event_id, [channel_id])), None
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


def _others_said(others: list) -> str:
    """What became of the other people on the connection, for the owner's toast; '' with none."""
    out = []
    moved = [o.who for o in others if o.outcome == output_feed.MOVE_MOVED]
    if moved:
        out.append(f'{join_labels(moved)} moved too.')
    for o in others:
        if o.outcome == output_feed.MOVE_MOVED:
            continue
        if o.outcome == output_feed.MOVE_STAYED:
            out.append(f'{o.who} stayed: {lower_first(o.why)}')
        elif o.outcome == output_feed.MOVE_ENDED:
            out.append(f'Nothing else would start for {o.who}, so that play ended.')
        elif o.outcome == output_feed.MOVE_TO_CARD:
            out.append(f'Nothing else would start for {o.who}, so it is showing its card.')
        else:
            raise ValueError(f'Unknown move outcome "{o.outcome}"')
    return ' '.join(out)


def _as_set(rule: MoveRule, data: dict, event_id) -> dict:
    """A move's body with the owner's answer in place of whatever the TV sent, for the play's game
    `event_id`. Which copies it covers is the reason's own, never the TV's to widen."""
    from . import channel_avoids
    from .database import SportsEvent
    event = db.session.get(SportsEvent, event_id) if event_id is not None else None
    game = channel_avoids.game_context(event) if event is not None else None
    reaches = {r['code']: r['reach'] for r in channel_avoids.reason_options(event_id is not None)}
    keeps = channel_avoids.keep_options(channel_avoids.MODE_MOVE, game)
    reason = data.get('reason')
    return {**data, 'like': True, 'keep': _set_keep(rule.keep, keeps, game),
            'reach': reaches.get(reason if isinstance(reason, str) else None, channel_avoids.REACH_ONE)}


def move(session, data: dict, where: str, source: str, whole: bool = True,
         rule: MoveRule = OWNER_RULE, reopen: bool = False, name_others: bool = False) -> tuple:
    """Move `session` with the stop-using dialog's answer (output_feed.move_by_hand,
    dev/changelog/1675, 1889): `keep` (channel_avoids.KEEPS), `reach`, `reason`, `note`, `like` (like_too()), and
    `channel_id`, the channel the dialog was opened on. `where` is where the person asked from,
    as a kept answer's own text says it ("Watching now", a TV's name), and `source` which of
    channel_avoids.MOVE_SOURCES that is. `session` is None for a
    play no longer held. `whole` is whether the asker is told a refusal's whole sentence, which
    is written for the owner: False (a TV on a login without full_refusals) gets its kind only.
    `rule` is what whoever asks may do, checked here and not only where the button is drawn: a
    move not allowed is refused with nothing kept, and an answer the owner set replaces the one
    sent. `reopen` is output_feed.move_by_hand()'s; the caller says so in its reply.

    A rule that `takes_others` moves everyone on the same connection, unless `others` in the body
    is false (the website dialog's switch). `name_others` is whether the reply says what became of
    each: the website's, and never a TV's.

    The answer is kept FIRST, in its own unit, and only then is the play asked to move
    (dev/changelog/2018), so a move that is refused, ends the play or finds the play already
    gone never loses it. An answer that cannot be kept is an error and nothing moves: the dialog
    stays open with it. Once it is kept the reply is a success whatever came of the move, with
    `moved` and a `message` saying both; Just this play keeps nothing, so a refused move is an
    error as it always was."""
    from . import channel_avoids
    if not may_move(rule):
        return {'error': f'{NOT_ALLOWED_TEXT}.'}, 403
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
    if rule.how == GUEST_MOVE_SET:
        data = _as_set(rule, data, event_id)
    choice = data.get('keep')
    answer = output_feed.MoveAnswer(choice, data.get('reach'), data.get('reason'), data.get('note'),
                                    like=bool(like_too(data, event_id, [channel_id])))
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
                                        reason=_move_reason(source), reopen=reopen,
                                        others=rule.takes_others and data.get('others') is not False)
    except output_feed.FeedRefused as exc:
        why_not = exc.message if whole else exc.short_message
        if kept is None:
            return {'error': why_not}, exc.status
        return kept_but(f'It could not move: {why_not}')
    others = _others_said(done.others) if name_others else ''
    if done.outcome in (output_feed.MOVE_ENDED, output_feed.MOVE_TO_CARD):
        if done.outcome == output_feed.MOVE_ENDED:
            why = ' '.join(x for x in (session.reason_text(), session.detail if whole else '') if x)
            said = f'Nothing else would start, so the play ended. {why}'.strip()
        else:
            said = 'Nothing else would start, so it is showing its card. It tries again by itself.'
        if others:
            said = f'{said} {others}'
        if kept is None:
            return {'error': said}, 409
        return kept_but(said)
    if done.outcome != output_feed.MOVE_MOVED:
        raise ValueError(f'Unknown move outcome "{done.outcome}"')
    left = f'"{done.from_name}"'
    said = saved or f'Nothing else changes: {left} is still used everywhere else.'
    if not saved and answer.like:
        said += f' For this play, {lower_first(LIKE_SAID)}'
    log.info('IPTV output: play %s moved by hand from %s to "%s", asked from %s (%s, %s, %s; %d other '
             'copies marked)', session.id, left, done.to_name, where, choice, answer.reach, answer.reason,
             kept.copies_marked if kept else 0)
    log_others = ', '.join(f'{o.who}: {o.outcome}' for o in done.others)
    if log_others:
        log.info('IPTV output: with play %s, the others on its connection: %s', session.id, log_others)
    return {'moved': True, 'moved_to': done.to_name, 'left': done.from_name,
            'left_channel_id': done.from_id, 'kept': kept.outcome if kept else None,
            'warning': False,
            'message': ' '.join(x for x in (_moved_to(done, whole), others, said) if x)}, 200
