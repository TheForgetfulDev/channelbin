"""The Sports pages and their actions (app/sports_data.py, DESIGN-sports-data.md 5, 11)."""
import logging
import threading
import time

from flask import Blueprint, abort, jsonify, render_template, request, url_for

from ..json_numbers import is_whole, whole_number, whole_number_or_none
from .. import channel_avoids, channel_likeness, check_skip, db, sports_data, sports_match, sports_skips, sports_times, sports_view, sports_words
from ..database import SportsLeague
from ..db_utils import in_ids
from ..fmt_utils import iso_or_none, join_labels

sports_bp = Blueprint('sports', __name__)
log = logging.getLogger(__name__)

#: A follow must name something a lookup just checked (design 5), so a request cannot invent a
#: league's name or number. Kept in memory: a restart only means looking it up again.
_CHECKED_TTL_SECONDS = 3600
_checked_lock = threading.Lock()
_checked_leagues = {}
_checked_teams = {}


def _remember(league: dict, team: dict = None):
    now = time.monotonic()
    with _checked_lock:
        _checked_leagues[league['tsdb_id']] = (now, league)
        if team:
            _checked_teams[team['team_id']] = (now, team)


def _recall(store: dict, key):
    with _checked_lock:
        hit = store.get(key)
    if hit is None or time.monotonic() - hit[0] > _CHECKED_TTL_SECONDS:
        return None
    return hit[1]


@sports_bp.route('/sports')
def sports_page():
    from ..database import RecordingProfile, UserPref
    from .recordings import read_section_pref
    args = request.args
    ctx = sports_view.all_context(games=args.get('games', sports_view.GAMES_ALL), every=bool(args.get('every')),
                                  tab=args.get('tab', sports_view.ALL_TAB_EVENTS))
    key = sports_view.ALL_LAYOUT_PREF_KEY
    return render_template(
        'sports.html', add_config=sports_view.add_dialog_config(),
        profiles=RecordingProfile.query.order_by(RecordingProfile.name).all(),
        layout=list(sports_view.ALL_LAYOUT), layout_cols=sports_view.ALL_LAYOUT_COLS,
        layout_names=sports_view.ALL_LAYOUT_NAMES,
        layout_pref=(layout_pref := read_section_pref(key)),
        layout_at=sports_view.layout_columns(layout_pref, sports_view.ALL_LAYOUT_COLS),
        layout_pref_phone=read_section_pref(key + '_phone'), layout_pref_key=key,
        settings_view='advanced' if (view := db.session.get(UserPref, sports_view.ALL_SETTINGS_VIEW_PREF))
        and view.value == '"advanced"' else 'basic', **ctx)


@sports_bp.route('/sports/<int:league_id>')
def league_page(league_id):
    from ..database import RecordingProfile, UserPref
    from .recordings import read_section_pref
    args = request.args
    ctx = sports_view.page_context(league_id, scope=args.get('scope', sports_view.SCOPE_FOLLOWED),
                                   games=args.get('games', sports_view.GAMES_ALL), every=bool(args.get('every')),
                                   feed_every=bool(args.get('feed_every')), feed_q=args.get('feed_q', ''),
                                   tab=args.get('tab', sports_view.TAB_GAMES))
    if ctx is None:
        abort(404)
    return render_template(
        'sports_league.html', add_config=sports_view.add_dialog_config(),
        # The shared record dialog's profile picker (_record_modal.html, dev/changelog/1539).
        profiles=RecordingProfile.query.order_by(RecordingProfile.name).all(),
        layout=list(sports_view.LAYOUT), layout_cols=sports_view.LAYOUT_COLS,
        layout_pref=(layout_pref := read_section_pref(sports_view.LAYOUT_PREF_KEY)),
        layout_at=sports_view.layout_columns(layout_pref),
        layout_pref_phone=read_section_pref(sports_view.LAYOUT_PREF_KEY + '_phone'),
        layout_pref_key=sports_view.LAYOUT_PREF_KEY,
        # Basic or Advanced on the Settings tab, kept for this page alone (design/standard.md 4.14).
        settings_view='advanced' if (view := db.session.get(UserPref, sports_view.SETTINGS_VIEW_PREF))
        and view.value == '"advanced"' else 'basic', **ctx)


#: A badge's stored name is a hash of its address, so the bytes behind one name never change.
BADGE_MAX_AGE = 7 * 24 * 3600


@sports_bp.route('/sports/badges/<name>')
def league_badge(name):
    """A league's mark on the Sports pages (design/standard.md 4.23): its badge, downloaded from
    TheSportsDB by this install's image worker, served to the person's own browser by its stored
    name. Nothing is fetched here, and only a badge is served, never a recording's poster. A
    badge whose file has gone is a 404: the page shows the sport's icon in its place."""
    from flask import send_from_directory
    from ..sports_images import badge_file
    from ..storage_dirs import SPORTS_IMAGES, image_dir
    from ..config import load_config
    cfg = load_config()
    if not badge_file(cfg, name):
        return jsonify({'error': 'No such badge'}), 404
    resp = send_from_directory(image_dir(cfg, SPORTS_IMAGES), name, max_age=BADGE_MAX_AGE)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


def _stored_league(tsdb_id):
    """The league ChannelBin already has with this TheSportsDB number, or None."""
    if not isinstance(tsdb_id, int) or isinstance(tsdb_id, bool):
        return None
    return SportsLeague.query.filter_by(tsdb_id=tsdb_id).first()


def _stored_payload(league) -> dict:
    """A league already here, in the shape a lookup answers, read from what is stored. Its names
    are not in it: following a league already here never rewrites them."""
    return {'tsdb_id': league.tsdb_id, 'name': league.name, 'sport': league.sport,
            'season': league.current_season}


def _worded(league: dict) -> dict:
    """A lookup's league with the word for one of its events (`one`) and several (`many`), read from
    its sport (app/sports_words.py), so the Add dialog never calls a race a game. Sent to the page
    only: the remembered check keeps TheSportsDB's own fields."""
    one, many = sports_words.noun(league.get('sport'))
    return {**league, 'one': one, 'many': many}


def _with_here(body: dict) -> dict:
    """A lookup's answer, with what the person follows now in its league when that league is here,
    so the dialog's picker starts from it (dev/changelog/1641)."""
    stored = _stored_league(body['league']['tsdb_id']) if body.get('league') else None
    body['here'] = sports_view.follow_state(stored) if stored is not None else None
    if body.get('league'):
        body['league'] = _worded(body['league'])
    return body


def _team_ids(raw):
    """(sorted team numbers, None), or (None, the error). Whole team numbers only, each once. 0 is
    how the whole league is stored, so a 0 beside a team would store both, and a repeat breaks the
    follow's unique key (dev/docs/BUGS.md 2026-11-15 @ 12:58:58 PM). A bool is an int to Python and
    is refused with the rest."""
    raw = raw if raw is not None else []
    if not isinstance(raw, list):
        return None, 'team_ids must be a list.'
    if not all(is_whole(t) and t > 0 for t in raw):
        return None, 'team_ids must be team numbers. Send none to follow the whole league.'
    return sorted(set(raw)), None


def _vouched(league: dict, stored, team_ids: list) -> tuple:
    """(teams a lookup just checked in this league, None), or ([], the 409 naming a team that is
    neither that nor one ChannelBin already knows plays in the league, sports_data.known_team_ids()).
    A follow may name only these, so a request cannot invent a team (design 5)."""
    checked, rest = [], []
    for team_id in team_ids:
        team = _recall(_checked_teams, team_id)
        if team is not None and team['league']['tsdb_id'] == league['tsdb_id']:
            checked.append(team)
        else:
            rest.append(team_id)
    if stored is not None and rest:
        known = sports_data.known_team_ids(stored.id)
        rest = [t for t in rest if t not in known]
    if not rest:
        return checked, None
    team = _recall(_checked_teams, rest[0])
    if team is not None:
        why = f'{team["team"]} plays in the {team["league"]["name"]}, not the {league["name"]}.'
    else:
        why = f'ChannelBin has not checked team {rest[0]} in the {league["name"]}, or the check has expired.'
    return [], (jsonify({'error': f'{why} Look the team up again first.'}), 409)


def _too_soon(exc: sports_data.TryAgain):
    return jsonify({'error': f'ChannelBin makes one call at a time to TheSportsDB, and one just went out. '
                             f'Try again in {exc.seconds} seconds.', 'retry_after': exc.seconds}), 409


@sports_bp.route('/api/sports/lookup', methods=['POST'])
def lookup():
    """Check what was picked or typed, with one call. Saves nothing. `best_match` marks the answer
    to a name search, which on the free key is TheSportsDB's single best match, never a list."""
    data = request.get_json(silent=True) or {}
    if data.get('tsdb_id'):
        kind, value = 'league', data['tsdb_id']
    else:
        text = data.get('text')
        kind, value = sports_data.parse_entry(text if isinstance(text, str) else '')
    if kind == 'team' and not value:
        return jsonify({'error': 'Type a league, a team or a link.'}), 400
    if kind == 'badlink':
        return jsonify({'error': 'That link is not a league or a team. Links look like '
                                 'https://www.thesportsdb.com/league/4391-NFL or '
                                 'https://www.thesportsdb.com/team/134936-philadelphia-eagles.'}), 400
    if kind == 'league' and not (str(value).isdecimal() and whole_number_or_none(str(value)) is not None):
        return jsonify({'error': 'That is not a league number.'}), 400
    if kind == 'league':
        # A league already here is answered from what is stored, with no call (dev/changelog/1641).
        stored = _stored_league(int(value))
        if stored is not None:
            return jsonify(_with_here({'success': True, 'league': _stored_payload(stored)}))
    try:
        if kind == 'league':
            league = sports_data.lookup_league(int(value))
            _remember(league)
            return jsonify({'success': True, 'league': _worded(league), 'here': None})
        if kind == 'teamlink':
            team = sports_data.lookup_team(value)
            _remember(team['league'], team)
            return jsonify(_with_here({'success': True, 'league': team['league'], 'team': team}))
        teams, defunct = sports_data.search_teams(value)
    except sports_data.TryAgain as exc:
        return _too_soon(exc)
    except sports_data.LeagueNotFound as exc:
        return jsonify({'error': str(exc)}), 404
    except sports_data.LookupFailed as exc:
        return jsonify({'error': str(exc)}), 502
    if not teams and defunct:
        found = (f'TheSportsDB\'s best match for "{value}" is {defunct[0]["team"]}, a defunct team, so it is'
                 if len(defunct) == 1 else
                 f'TheSportsDB found only defunct teams for "{value}" ({join_labels([t["team"] for t in defunct])}), '
                 'so they are')
        return jsonify({'error': f'{found} left out. Type more of the name, such as the city and nickname.'}), 404
    if not teams:
        return jsonify({'error': f'TheSportsDB found no team called "{value}". A league with no teams, such as a '
                                 'racing series, can be added with its number or a link to its page on TheSportsDB.'}), 404
    for team in teams:
        _remember(team['league'], team)
    skipped = [t['team'] for t in defunct]
    if len(teams) == 1:
        return jsonify(_with_here({'success': True, 'league': teams[0]['league'], 'team': teams[0],
                                   'best_match': True, 'skipped': skipped}))
    # Each choice says what is followed in its league, as a single answer does (_with_here).
    choices = []
    for team in teams:
        stored = _stored_league(team['league']['tsdb_id'])
        choices.append({**team, 'league': _worded(team['league']),
                        'here': sports_view.follow_state(stored) if stored is not None else None})
    return jsonify({'success': True, 'choices': choices, 'skipped': skipped})


@sports_bp.route('/api/sports/leagues', methods=['POST'])
def add_league():
    """Follow a league, whole or just `team_ids` of it, replacing what the person followed in it. A
    league or team must be one a lookup just checked, or one ChannelBin already has, so a request
    cannot invent a name or a number (design 5)."""
    data = request.get_json(silent=True) or {}
    team_ids, error = _team_ids(data.get('team_ids'))
    if error:
        return jsonify({'error': error}), 400
    # Anything but a whole number names no league, and a list or an object cannot be looked up at all.
    tsdb_id = data.get('tsdb_id')
    if not isinstance(tsdb_id, int) or isinstance(tsdb_id, bool):
        tsdb_id = None
    stored = _stored_league(tsdb_id)
    league = _recall(_checked_leagues, tsdb_id) or (_stored_payload(stored) if stored else None)
    if league is None:
        return jsonify({'error': 'Look that league up again first: the check has expired.'}), 409
    checked, refused = _vouched(league, stored, team_ids)
    if refused:
        return refused
    before = _sports_served()
    league_id = sports_data.follow_league(league, team_ids, checked)
    sports_data.ensure_worker()
    return jsonify({'success': True, 'id': league_id, 'cut': _cut_unserved(before)})


@sports_bp.route('/api/sports/leagues/<int:league_id>/following', methods=['PUT'])
def set_following(league_id):
    """What a person follows in this league: `team_ids`, or the whole league with none. Each team is
    one a lookup just checked in the league, stored with its name, or one ChannelBin already has."""
    data = request.get_json(silent=True) or {}
    team_ids, error = _team_ids(data.get('team_ids') or [])
    if error:
        return jsonify({'error': error}), 400
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    checked, refused = _vouched({'tsdb_id': league.tsdb_id, 'name': league.name}, league, team_ids)
    if refused:
        return refused
    before = _sports_served()
    if not sports_data.set_following(league_id, team_ids, checked):
        return jsonify({'error': 'That league no longer exists.'}), 404
    sports_data.ensure_worker()
    return jsonify({'success': True, 'cut': _cut_unserved(before)})


@sports_bp.route('/api/sports/leagues/<int:league_id>/following', methods=['DELETE'])
def stop_following(league_id):
    before = _sports_served()
    if not sports_data.stop_following(league_id):
        return jsonify({'error': 'That league no longer exists.'}), 404
    sports_data.ensure_worker()
    return jsonify({'success': True, 'cut': _cut_unserved(before)})


@sports_bp.route('/api/sports/leagues/<int:league_id>/feed-channels', methods=['PUT'])
def set_feed_channel(league_id):
    """Turn one of this league's sports channels on the output feed on or off: a team's channel
    (`team_id`), or the league's numbered channels with none (app/sports_feed.py)."""
    from .. import output_feed, sports_feed
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('enabled'), bool):
        return jsonify({'error': 'enabled must be true or false.'}), 400
    try:
        team_id = whole_number(data.get('team_id') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'team_id must be a number.'}), 400
    if team_id < 0:
        return jsonify({'error': 'team_id must be a number.'}), 400
    before = None if data['enabled'] else _sports_served()
    try:
        if team_id:
            done = sports_feed.set_team_channel(league_id, team_id, data['enabled'])
        else:
            done = sports_feed.set_league_channels(league_id, data['enabled'], output_feed.guide_horizon())
    except sports_feed.NotFollowed as exc:
        return jsonify({'error': str(exc)}), 409
    if done is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    return jsonify({'success': True, 'cut': _cut_unserved(before)})


@sports_bp.route('/api/sports/leagues/<int:league_id>/espn', methods=['PUT'])
def set_league_espn(league_id):
    """A person's switch for asking ESPN about this league (app/sports_espn.py, dev/changelog/2066).
    Off stops its ESPN calls and hides its ESPN facts; on registers its days and wakes the worker."""
    from .. import sports_espn
    from ..config import load_config
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('enabled'), bool):
        return jsonify({'error': 'enabled must be true or false.'}), 400
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    if sports_espn.league_spec(league) is None:
        return jsonify({'error': 'ESPN is not asked about this league.'}), 409
    if not sports_espn.set_league_enabled(league_id, data['enabled'], load_config()):
        return jsonify({'error': 'That league no longer exists.'}), 404
    if data['enabled']:
        sports_data.ensure_worker()
    return jsonify({'success': True})


@sports_bp.route('/api/sports/event-channels', methods=['PUT'])
def set_event_channels():
    """A person's switch for taking games from PPV, event and team channels
    (app/event_channels.py, dev/changelog/2372). Everything that picks a game's channel reads it
    as it picks; the rules that name a league are checked again now rather than at the next sweep."""
    from .. import event_categories, event_channels
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('enabled'), bool):
        return jsonify({'error': 'enabled must be true or false.'}), 400
    event_channels.set_used_for_sports(data['enabled'])
    log.info('Sports: %s turned %s', event_channels.SWITCH_NAME, 'on' if data['enabled'] else 'off')
    event_categories.look_again(f'{event_channels.SWITCH_NAME} was changed')
    return jsonify({'success': True, 'enabled': data['enabled']})


@sports_bp.route('/api/sports/event-categories')
def event_category_list():
    """Every category on the accounts, with whether it counts as PPV, event or team channels and
    what says so: the Settings tab's table and its Add categories dialog."""
    from .. import event_categories
    return jsonify({'success': True, **event_categories.listing()})


@sports_bp.route('/api/sports/event-categories', methods=['PUT'])
def set_event_categories():
    """A person's answer on whether these categories (`names`) are PPV, event or team channels
    (`counts`: true, false, or null to take the answer back). The checks on record follow in the
    background (app/event_categories.py)."""
    from .. import event_categories
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    names, counts = data.get('names'), data.get('counts')
    if (not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names)
            or 'counts' not in data or not (counts is None or isinstance(counts, bool))):
        return jsonify({'error': 'names must be a list of category names, and counts true, false or null.'}), 400
    if not event_categories.answer(names, counts):
        return jsonify({'error': 'None of your accounts has a category of that name any more.'}), 404
    return jsonify({'success': True, **event_categories.listing()})


@sports_bp.route('/api/sports/up-next', methods=['PUT'])
def set_up_next():
    """Turn an Up next channel on the output feed on or off: a league's (`league_id`), or the one
    for everything followed with `league_id` 0 (app/sports_up_next.py)."""
    from .. import sports_up_next
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('enabled'), bool):
        return jsonify({'error': 'enabled must be true or false.'}), 400
    try:
        league_id = whole_number(data.get('league_id') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'league_id must be a number.'}), 400
    if league_id < 0:
        return jsonify({'error': 'league_id must be a number.'}), 400
    try:
        done = sports_up_next.switch(league_id, data['enabled'])
    except sports_up_next.NotFollowed as exc:
        return jsonify({'error': str(exc)}), 409
    if done is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    return jsonify({'success': True, **done})


def _sports_served():
    """Before a person's act that can stop a sports channel being served: what is served now
    (output_feed.sports_served_now; None and no query while no sports channel is being played)."""
    from .. import output_feed
    return output_feed.sports_served_now()


def _cut_unserved(before) -> int:
    """After that act has committed: end the plays of every sports channel the act stopped being
    served (output_feed.stop_unserved_sports)."""
    from .. import output_feed
    return output_feed.stop_unserved_sports(before)


@sports_bp.route('/api/sports/events/<int:event_id>/live-now', methods=['PUT'])
def set_live_now(event_id):
    """Start broadcast or Stop broadcast for one game (app/sports_feed.py::set_live_now,
    dev/changelog/1530, 1644).
    The page names the game and nothing else: which channels play it and until when are worked
    out here, from what is stored now."""
    from datetime import datetime
    from .. import output_feed, sports_feed
    from ..channel_groups import blocked_account_ids_now
    from ..tz_utils import get_display_tz, is_24h
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('on'), bool):
        return jsonify({'error': 'Say whether to start or stop the broadcast.'}), 400
    fcfg = output_feed.feed_config()
    _before, after = output_feed.sports_window(fcfg)
    now = datetime.utcnow()
    try:
        done = sports_feed.set_live_now(event_id, data['on'], after, now=now, blocked=blocked_account_ids_now(),
                                        allowed=output_feed.allowed_account_ids(fcfg))
    except sports_feed.LiveNowRefused as exc:
        return jsonify({'error': str(exc)}), 409
    if done is None:
        return jsonify({'error': 'That event is no longer in the schedule.'}), 404
    if done['on']:
        log.info('Sports channels: broadcast started early for %s (event %d) on %s, until %s UTC',
                 done['game'], event_id, join_labels(done['channels']), done['until'])
        # A play on a waiting screen moves to the game now, not at its next re-check.
        output_feed.recheck_waiting()
        message = (f'Broadcasting {done["game"]} early, until '
                   f'{sports_feed.at_clause(done["until"], now, get_display_tz(), is_24h())}.')
    else:
        if done['was_on']:
            log.info('Sports channels: early broadcast stopped for %s (event %d)', done['game'], event_id)
        message = f'Stopped the early broadcast of {done["game"]}.'
    return jsonify({'success': True, 'on': done['on'], 'message': message})


@sports_bp.route('/api/sports/leagues/<int:league_id>', methods=['DELETE'])
def delete_league(league_id):
    before = _sports_served()
    league = db.session.get(SportsLeague, league_id)
    tsdb_id = league.tsdb_id if league is not None else None
    try:
        deleted = sports_data.delete_league(league_id)
    except sports_data.LeagueInUse as exc:
        return jsonify({'error': str(exc)}), 409
    if not deleted:
        return jsonify({'error': 'That league no longer exists.'}), 404
    # Its Game time settings and skip words go with it; Stop following keeps them (app/sports_times.py,
    # app/sports_skips.py).
    for what, forget in (('game time settings', sports_times.forget_league),
                         ('skip words and lengths', sports_skips.forget_league)):
        try:
            if tsdb_id is not None and forget(tsdb_id):
                log.info('Sports: league %s deleted, and its %s with it', tsdb_id, what)
        except OSError as exc:
            # The league is gone either way; left behind, its answers only name a league nobody follows.
            log.warning('Sports: league %s deleted, but its %s could not be removed from config.yaml: %s',
                        tsdb_id, what, exc)
    sports_data.ensure_worker()
    return jsonify({'success': True, 'cut': _cut_unserved(before)})


# ---------------------------------------------------------------------------
# Which time a game goes by (app/sports_times.py, dev/changelog/1630)
# ---------------------------------------------------------------------------

def _game_time_changes(data: dict, league: bool) -> dict:
    """The submitted answers as sports_times takes them: an empty choice or box on a league page
    is None, its default again. A number that is not a whole number is left as sent, for
    sports_times.problem() to name."""
    out = {}
    for key, value in data.items():
        if (league or key.endswith('_format')) and value in ('', None):
            # On Sports an empty format is "none chosen yet" (dev/changelog/1807).
            out[key] = None
        elif (key in ('cover_both_minutes', 'wait_hours', 'check_profile') and isinstance(value, str)
              and value.strip().isdecimal() and whole_number_or_none(value.strip()) is not None):
            # A profile's id comes from a select as text; game_check.PROFILE_GLOBAL stays as sent.
            # Digits past what SQLite stores stay text, which the save refuses in its own words.
            out[key] = whole_number(value.strip())
        else:
            out[key] = value
    return out


@sports_bp.route('/api/sports/leagues/<int:league_id>/game-times', methods=['PUT'])
def set_league_game_times(league_id):
    """One league's own answers to which time a game goes by; an empty one uses the default."""
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    data = request.get_json(silent=True) or {}
    changes = _game_time_changes(data, league=True)
    pid = changes.get('check_profile')
    if is_whole(pid):
        from ..database import HealthCheckProfile
        if db.session.get(HealthCheckProfile, pid) is None:
            return jsonify({'error': 'That health check profile no longer exists.'}), 400
    try:
        rule = sports_times.set_league(league.tsdb_id, changes)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    log.info('Sports: %s game time settings %s', league.name, rule.own or 'back to the default')
    return jsonify({'success': True, 'go_by': rule.go_by, 'own': rule.own})


@sports_bp.route('/api/sports/leagues/<int:league_id>/check-plan')
def league_check_plan(league_id):
    """What a league page's How far the check goes dialog offers (dev/changelog/1840, mockup 74):
    the default numbers from Settings, the league's own (None when it has none), each in words,
    and what "working at the league's quality" means for it. Saved through the game-times PUT, as
    `check_plan`. Reads only."""
    from .. import game_check as gc
    from ..config import load_config
    from ..game_quality import SIDE_RECORD, Choice
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    cfg = load_config()
    rule = sports_times.Rules(cfg).of(league.tsdb_id)
    one, _many = sports_view.league_nouns(league)
    default, own = gc.default_numbers(cfg), rule.check_plan

    def words(d):
        return f"{gc.how_words(d['rule'], d['count'], d['accounts'], d['max_checks']).capitalize()}."
    return jsonify({
        'success': True, 'league': league.name, 'one': one,
        'intro': (f"How far ChannelBin's own check of a {one}'s channels goes before it starts, for "
                  f"{league.name}: a recording's check, and the check of a {one} nobody records when "
                  "Check channels before asks for one. A recording's check still ends in time for the "
                  "start, and a long one gives the tester up to another recording's check or a health "
                  'check that is due.'),
        'default': default, 'own': own,
        'default_words': words(default), 'own_words': words(own) if own else 'Choose below.',
        'settings_url': url_for('settings.settings', q='channel_testing.game_check'),
        'quality': gc.quality_counts_words(Choice(SIDE_RECORD, rule.quality(SIDE_RECORD),
                                                  rule.quality_format(SIDE_RECORD)), league.name),
    })


@sports_bp.route('/api/sports/leagues/<int:league_id>/auto-check')
def league_auto_check(league_id):
    """What a league page's Automatic health checks dialog acts on (app/game_auto_check.py, mockup
    80): the league's answer and each team's, the teams that could have one, the health check
    profiles, and for each game on the page (`events`, ids) what its readout estimates from: the
    accounts of the streams carrying it, how long ago each was last checked, and what the game has
    so far. A fixed handful of queries whatever the count, and no walk. Reads only."""
    from datetime import datetime
    from .. import game_auto_check as gac
    from .. import game_check as gc
    from ..channel_tester import health_check_profile_payload
    from ..config import load_config
    from ..database import HealthCheckProfile, SportsEvent, SportsFollow, SportsTeam
    from ..duplicate_streams import own_key, stream_keys
    from ..game_quality import SIDE_RECORD, Choice
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    cfg = load_config()
    now = datetime.utcnow()
    rule = sports_times.Rules(cfg).of(league.tsdb_id)
    try:
        ids = [whole_number(i) for i in (request.args.get('events') or '').split(',') if i.strip()]
    except ValueError:
        return jsonify({'error': 'events must be a list of numbers.'}), 400
    events = (SportsEvent.query.filter(in_ids(SportsEvent.id, ids), SportsEvent.league_id == league.id).all()
              if ids else [])
    one, many = sports_view.league_nouns(league)
    follows = SportsFollow.query.filter_by(league_id=league.id).all()
    whole = any(f.team_tsdb_id == 0 for f in follows)
    followed = {f.team_tsdb_id for f in follows if f.team_tsdb_id}
    playing = {}
    for home, home_name, away, away_name in db.session.query(
            SportsEvent.home_team_id, SportsEvent.home_name, SportsEvent.away_team_id, SportsEvent.away_name
    ).filter(SportsEvent.league_id == league.id, SportsEvent.home_team_id > 0).distinct():
        playing[home] = home_name
        playing[away] = away_name
    own = rule.team_checks or {}
    team_ids = set(playing) | followed | set(own)
    names = dict(db.session.query(SportsTeam.tsdb_id, SportsTeam.full_name)
                 .filter(SportsTeam.tsdb_id.in_(team_ids)).all()) if team_ids else {}

    def name(t):
        return names.get(t) or playing.get(t) or f'Team {t}'
    pickable = sorted(({'id': t, 'name': name(t)} for t in team_ids
                       if t and t not in own and (whole or t in followed)), key=lambda t: t['name'].lower())
    carried = sports_match.carrying_channels([e.id for e in events], now)
    all_ids = sorted(set().union(*carried.values())) if carried else []
    stream_of = stream_keys(all_ids)
    able = gc.checking_accounts(all_ids, cfg)
    ended = check_skip.last_checked(all_ids)
    have = gac.progress(events, cfg, now)
    games = []
    for e in sorted(events, key=lambda ev: gc.game_start(ev) or now):
        firsts = {}
        for cid in sorted(carried.get(e.id, ())):
            firsts.setdefault(stream_of.get(cid, own_key(cid)), cid)
        reps = sorted(firsts.values())
        prog = have.get(e.id, gac.Progress())
        start = gc.game_start(e)
        games.append({
            'id': e.id, 'name': sports_data.event_game_name(e), 'home': e.home_team_id or None,
            'away': e.away_team_id or None, 'started': start is not None and start <= now,
            'followed': whole or e.home_team_id in followed or e.away_team_id in followed,
            'order': [able[cid] for cid in reps if cid in able],
            'checked_ago': [int((now - ended[cid]).total_seconds()) if cid in ended else None
                            for cid in reps if cid in able],
            'checked': len(prog.checked), 'worked': len(prog.working)})
    profiles = HealthCheckProfile.query.order_by(HealthCheckProfile.name).all()
    plan = gc.league_plan(rule, cfg)
    return jsonify({
        'success': True, 'league': league.name, 'one': one, 'many': many,
        'whole': whole, 'followed': bool(follows),
        'league_answer': gac.payload(rule.auto_check),
        'league_words': (gac.answer_words(rule.auto_check, one, gac.profile_names(cfg))
                         if gac.is_on(rule.auto_check) else gac.off_words(one)),
        'teams': sorted(({'id': t, 'name': name(t), 'answer': gac.payload(a), 'followed': whole or t in followed}
                         for t, a in own.items()), key=lambda t: t['name'].lower()),
        'pickable': pickable,
        'profiles': health_check_profile_payload(cfg.get('channel_testing', {}), profiles)['profiles'],
        'profiles_url': url_for('health_check_profiles.health_check_profiles_list'),
        'defaults': {'rule': plan.rule, 'count': plan.count, 'accounts': plan.accounts,
                     'max_checks': plan.max_checks},
        'skip_hours': check_skip.HOURS_DEFAULT,
        'quality': gc.quality_counts_words(Choice(SIDE_RECORD, rule.quality(SIDE_RECORD),
                                                  rule.quality_format(SIDE_RECORD)), league.name),
        'games': games,
    })


@sports_bp.route('/api/sports/leagues/<int:league_id>/auto-check', methods=['PUT'])
def set_league_auto_check(league_id):
    """Save a league's automatic health check (`team` null) or one team's own (app/game_auto_check.py,
    mockup 80). `answer`: the choices, null for off on the league and for "the league's" on a team,
    or "off" for a team switched off on purpose."""
    from .. import game_auto_check as gac
    from ..database import HealthCheckProfile
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    data = request.get_json(silent=True) or {}
    team = data.get('team')
    if team is not None and (not is_whole(team) or team < 1):
        return jsonify({'error': 'team must be a team id or null.'}), 400
    answer = data.get('answer')
    if not (answer is None or isinstance(answer, dict) or answer == gac.OFF):
        return jsonify({'error': 'Choose how far the check goes.'}), 400
    if team is not None and answer is not None:
        from sqlalchemy import or_
        from ..database import SportsEvent, SportsFollow
        plays = db.session.query(SportsEvent.id).filter(
            SportsEvent.league_id == league.id,
            or_(SportsEvent.home_team_id == team, SportsEvent.away_team_id == team)).first() is not None
        follows = SportsFollow.query.filter_by(league_id=league.id, team_tsdb_id=team).first() is not None
        if not (plays or follows):
            return jsonify({'error': f'That team does not play in {league.name}.'}), 400
    if isinstance(answer, dict) and answer.get('profile') is not None:
        pid = answer['profile']
        if not is_whole(pid) or db.session.get(HealthCheckProfile, pid) is None:
            return jsonify({'error': 'That health check profile no longer exists.'}), 400
    try:
        rule = sports_times.set_auto_check(league.tsdb_id, team, answer)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    gac.forget_looks()
    log.info('Sports: %s automatic health check%s: %s', league.name, f' for team {team}' if team else '',
             answer if answer is not None else ('off' if team is None else "the league's"))
    return jsonify({'success': True, 'league_answer': gac.payload(rule.auto_check),
                    'teams': {str(t): gac.payload(a) for t, a in (rule.team_checks or {}).items()}})


@sports_bp.route('/api/sports/game-times', methods=['PUT'])
def set_default_game_times():
    """The default every league goes by unless its own page says otherwise."""
    data = request.get_json(silent=True) or {}
    try:
        rule = sports_times.set_default(_game_time_changes(data, league=False))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    log.info('Sports: default game time settings: go by %s, cover both up to %d minutes, from %d hours before',
             rule.go_by, rule.cover_both_minutes, rule.wait_hours)
    return jsonify({'success': True, 'go_by': rule.go_by})


# ---------------------------------------------------------------------------
# The words and lengths that keep a listing out (app/sports_skips.py, dev/changelog/1634)
# ---------------------------------------------------------------------------

@sports_bp.route('/api/sports/leagues/<int:league_id>/skip-words', methods=['PUT'])
def set_skip_words(league_id):
    """Add one word to a league's list (`add`) or take one off (`remove`), on the list the page shows
    (`kind`)."""
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    data = request.get_json(silent=True) or {}
    # The list the page shows, which it names (sports_view.skips_context).
    kind = data.get('kind')
    if kind not in sports_skips.KINDS:
        return jsonify({'error': 'Say which list: game or race.'}), 400
    try:
        if isinstance(data.get('add'), str) and 'remove' not in data:
            _skips, word = sports_skips.add_word(league.tsdb_id, kind, data['add'])
            log.info('Sports: %s skips listings that say "%s"', league.name, word)
        elif isinstance(data.get('remove'), str) and 'add' not in data:
            sports_skips.remove_word(league.tsdb_id, kind, data['remove'])
            word = sports_skips.clean_word(data['remove'])
            log.info('Sports: %s no longer skips listings that say "%s"', league.name, word)
        else:
            return jsonify({'error': 'Send one word to add or to remove.'}), 400
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'success': True, 'word': word})


@sports_bp.route('/api/sports/leagues/<int:league_id>/skip-words', methods=['DELETE'])
def restore_skip_words(league_id):
    """Restore defaults: the built-in words and lengths for this league."""
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    sports_skips.restore(league.tsdb_id)
    log.info('Sports: %s skip words and lengths restored to the defaults', league.name)
    return jsonify({'success': True})


@sports_bp.route('/api/sports/leagues/<int:league_id>/skip-minutes', methods=['PUT'])
def set_skip_minutes(league_id):
    """A league's own shortest listing of one kind; empty is the built-in again."""
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    data = request.get_json(silent=True) or {}
    value = data.get('minutes')
    if value == '':
        value = None
    elif isinstance(value, str) and value.strip().isdecimal():
        # Digits past what SQLite stores stay text, which the save below refuses.
        number = whole_number_or_none(value.strip())
        value = value if number is None else number
    try:
        skips = sports_skips.set_minutes(league.tsdb_id, data.get('length'), value)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    log.info('Sports: %s shortest %s listing is %d minutes', league.name, data.get('length'),
             skips.minutes(data.get('length')))
    return jsonify({'success': True, 'minutes': skips.minutes(data.get('length'))})


# ---------------------------------------------------------------------------
# Matches, names and categories (app/sports_match.py, design 5.1, 5.2, 11)
# ---------------------------------------------------------------------------

def _ids(raw):
    if not isinstance(raw, list):
        raise ValueError('match_ids must be a list.')
    return [whole_number(i) for i in raw]


@sports_bp.route('/api/sports/events/<int:event_id>/listings')
def event_listings(event_id):
    """The listings dialog (dev/changelog/1845): every channel whose guide listing names this event,
    each once, in a section per kind of listing (sports_view.listings_view()), the channels taken off
    it with each answer, and the event channels whose names name it. A row is a provider stream, with every
    account carrying it (dev/changelog/1879)."""
    from datetime import datetime
    from ..config import load_config
    from ..database import SportsEvent, SportsLeague
    from ..tz_utils import get_display_tz, is_24h
    from .. import db
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return jsonify({'error': 'That event is no longer stored.'}), 404
    league = db.session.get(SportsLeague, event.league_id)
    tz, h24 = get_display_tz(), is_24h()
    view = sports_view.listings_view(event, league, load_config(), datetime.utcnow(), tz, h24)
    names = sports_match.name_rows(event_id)
    groups = [g for sec in view['sections'] for g in sec['groups']]
    removed = view['removed']['rows'] + [n for n in names if n['wrong']]
    for row in [c for g in groups for c in g['channels']] + names + view['removed']['rows']:
        row['url'] = url_for('channels.channel_detail', channel_id=row['channel_id'])
        # A row is a provider stream: each account's pill opens that account's copy of it.
        for copy in row['copies']:
            copy['url'] = url_for('channels.channel_detail', channel_id=copy['channel_id'])
    # Each removed row's answer, with why and how far (dev/changelog/1889); None for a Wrong match
    # made before answers were kept.
    answers = channel_avoids.answers_view([r['answer_id'] for r in removed], tz, h24)
    for row in removed:
        row['answer'] = answers.get(row['answer_id'])
    return jsonify({'success': True, **view, 'names': names,
                    'skipped': sports_match.skipped_listings(event_id, tz, h24, one=view['one']),
                    'league': league.name if league is not None else '',
                    'matchup': bool(event.home_team_id or event.away_team_id),
                    'tsdb_url': f'https://www.thesportsdb.com/event/{event.tsdb_id}'})


@sports_bp.route('/api/sports/events/<int:event_id>/record')
def event_record(event_id):
    """What a league page's Record opens the record dialog on for this game (dev/changelog/1539):
    the listing a rule for the league would pick, a replay, or an event channel, each with the
    dialog's notice saying which and why. Reads only; the save is the ordinary create path."""
    payload, status = sports_view.record_offer(event_id)
    return jsonify(payload), status


@sports_bp.route('/api/sports/events/<int:event_id>/channel-now')
def event_channel_now(event_id):
    """Channel it would use (dev/changelog/1639): the channel a recording of this game would start
    on if it started now, and the one its sports channel would play, each with why. Reads only."""
    payload, status = sports_view.channel_now(event_id)
    return jsonify(payload), status


@sports_bp.route('/api/sports/events/<int:event_id>/channels')
def event_channels(event_id):
    """A game's channel list (dev/changelog/1806, mockup 68): its channels in the order a
    recording starts on them and moves along them, each with its health and latest check, the last
    check of them and whether one is running. `?recording=<id>` gives that recording's order (its
    channel first). Reads only; Channel it would use's answer is /channel-now."""
    from ..database import Recording, SportsEvent, SportsLeague
    from ..sports_match import recording_live_game
    from ..config import load_config
    from datetime import datetime
    from .. import game_check as gc
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return jsonify({'error': 'That game is no longer stored.'}), 404
    rec = None
    rid = request.args.get('recording', type=whole_number)
    if rid is not None:
        rec = db.session.get(Recording, rid)
        found = recording_live_game(rec) if rec is not None else None
        if found is None or found.id != event.id:
            return jsonify({'error': 'That recording is not of this game.'}), 400
    cfg = load_config()
    league = db.session.get(SportsLeague, event.league_id)
    one = sports_view.event_noun(league, event)
    listed = gc.channel_list(event, cfg, datetime.utcnow(), rec, one)
    last = gc.last_pass(event)
    # The league's own numbers or the defaults (dev/changelog/1840): what its check goes by.
    plan = gc.plan_for(event, cfg)
    held = gc.held_recording_ids(event)
    return jsonify({
        'success': True, 'game': listed['game'], 'one': one, 'channels': listed['channels'],
        'note': listed['note'],
        # What Make a channel collection would put in one, read as yes or no: the copies carrying it,
        # which the walk above can differ from (dev/changelog/1839). The league page counts them
        # by stream (dev/changelog/1879).
        'carrying': len(sports_match.carrying_channel_ids(event.id, datetime.utcnow())),
        # The league's two quality choices over this game's channels (app/game_quality.py,
        # dev/changelog/1807), and where they are set.
        'quality': ({**listed['quality'],
                     'settings': (f"Set on {league.name if league else 'its league'}'s {one} time settings "
                                  "card; a merged channel follows its own format setting.")}
                    if listed['quality'] else None),
        # Whether it is checked on its own, and how far a check run now goes: two lines of the list's
        # Details (dev/changelog/2091).
        'plan': gc.plan_words(event, one, cfg, many=sports_view.event_many(league, event)),
        'how': plan.how_words(),
        'last': ({'at': f"{last['at'].isoformat()}Z", 'summary': last['summary'], 'manual': last['manual'],
                  'auto': last['auto']}
                 if last else None),
        'running': gc.running_pass(event.id, held + ([rec.id] if rec is not None else [])),
        'wanted': plan.count, 'max_checks': plan.ceiling,
        # The game's check page, where a check is followed and stopped (dev/changelog/1888).
        'check_url': url_for('sports.game_check_page', event_id=event.id),
    })


def _league_profile_chosen(league, cfg) -> bool:
    """Whether `league` chose its own health check profile (dev/changelog/1840)."""
    return sports_times.Rules(cfg).of(league.tsdb_id).check_profile is not None


@sports_bp.route('/api/sports/events/<int:event_id>/check')
def event_check_setup(event_id):
    """What a game's health check dialog offers (dev/changelog/1835): the health check profiles
    with each one's settings, the choices it opens on (the automatic check's numbers), how many
    channels it could check on how many accounts and when each was last checked
    (dev/changelog/1947), and the league's recording quality, which is what "working at the
    quality wanted" means. It opens on the league's own profile and numbers,
    or the defaults in Settings (game_check.plan_for(), dev/changelog/1840). Asked when the dialog
    opens, never per row."""
    from datetime import datetime
    from .. import game_check as gc
    from ..channel_tester import get_status, health_check_profile_payload
    from ..config import load_config
    from ..database import HealthCheckProfile, SportsEvent
    from ..game_quality import SIDE_RECORD, choice_for
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return jsonify({'error': 'That game is no longer stored.'}), 404
    cfg = load_config()
    league = db.session.get(SportsLeague, event.league_id)
    one = sports_view.event_noun(league, event)
    plan = gc.plan_for(event, cfg)
    choice = choice_for(event, SIDE_RECORD, cfg)
    reach = gc.check_reach(event, cfg, datetime.utcnow(), one)
    profiles = HealthCheckProfile.query.order_by(HealthCheckProfile.name).all()
    return jsonify({
        'success': True, 'game': sports_data.event_game_name(event), 'one': one,
        'reach': reach,
        'profiles': health_check_profile_payload(cfg.get('channel_testing', {}), profiles)['profiles'],
        'profiles_url': url_for('health_check_profiles.health_check_profiles_list'),
        'defaults': {'rule': plan.rule, 'count': plan.count, 'accounts': plan.accounts,
                     'max_checks': plan.max_checks, 'profile_id': plan.profile_id},
        # What the hours of Skip channels already checked start on; whether it is on starts on
        # the chosen profile's answer.
        'skip_hours': check_skip.HOURS_DEFAULT,
        'opens_on': (f"It opens on {league.name}'s own settings for its check before a {one}."
                     if league is not None and (plan.own or _league_profile_chosen(league, cfg)) else ''),
        'quality': gc.quality_counts_words(choice, league.name if league else ''),
        'busy': bool(get_status()['is_running']),
    })


@sports_bp.route('/api/sports/events/<int:event_id>/collection')
def event_collection_offer(event_id):
    """What Make a channel collection opens on (dev/changelog/1839, 2266, mockup 73): the channels
    carrying the game, best ranked first (channel_groups.effective_score()), a provider stream once as a collection holds it and the
    league page counts it (dev/changelog/1879); the name the collection starts with; the explainer
    in the sport's word; and when the game ends (the latest end among those listings, read once,
    where a delete date starts). 409 when nothing carries the game. Reads only."""
    from datetime import datetime
    from ..channel_groups import effective_score
    from ..database import Account, Channel, SportsEvent
    from ..duplicate_streams import stream_keys
    from ..sports_match import carrying_ends
    from ..tz_utils import to_local
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return jsonify({'error': 'That game is no longer stored.'}), 404
    league = db.session.get(SportsLeague, event.league_id)
    one = sports_view.event_noun(league, event)
    ends = carrying_ends(event.id, datetime.utcnow())
    if not ends:
        return jsonify({'error': f'Nothing carries this {one} live, so there are no channels to put '
                                 'in a channel collection.'}), 409
    channels = Channel.query.filter(Channel.id.in_(sorted(ends))).all()
    accounts = {a.id: a for a in Account.query.filter(Account.id.in_({c.account_id for c in channels}))}
    channels.sort(key=lambda c: (-effective_score(c), c.name.lower(), c.id))
    stream_of = stream_keys(ends)
    rows, seen = [], set()
    for c in channels:
        if stream_of[c.id] in seen:
            continue
        seen.add(stream_of[c.id])
        a = accounts.get(c.account_id)
        rows.append({'channel_id': c.id, 'channel_name': c.name,
                     'account_color': a.color if a else None, 'account_name': a.name if a else '',
                     'health': None if c.health_score is None else round(effective_score(c))})
    end = max((e for e in ends.values() if e is not None), default=None)
    start = event.guide_start or event.start_at
    day = to_local(start) if start else None
    game = sports_data.event_game_name(event)
    return jsonify({
        'success': True, 'event_id': event.id, 'one': one, 'game': game,
        'name': f"{game} - {day.strftime('%b ')}{day.day}" if day else game,
        'why': (f"You don't need this to check, record or stream this {one} once. You can do all of that "
                'from the event list. A channel collection gives these channels a health check of their '
                'own that repeats, to build up history on a lot of channels, or to keep checking a '
                f"league's usual channels between {one}s."),
        'end': iso_or_none(end),
        'channels': rows,
    })


@sports_bp.route('/api/sports/events/<int:event_id>/check', methods=['POST'])
def check_event_channels(event_id):
    """Start a game's health check (dev/changelog/1806, 1835): check its channels now, in its
    list's order, on a thread of its own. A person's own choices - `rule`, `count`, `accounts`,
    `max_checks`, `profile_id` (game_check.plan_from()) - say how far it goes and which profile
    its checks run on; without them it runs on its league's (game_check.plan_for()). `recording_id`
    checks for that recording, as its own check before it starts would, on those only.
    400 for a choice that cannot be used, 409 with the reason when nothing could start (no channel
    can be checked; the tester busy or wanted soon, with `can_wait`). With `wait: true` a check the
    tester cannot take now waits in line and starts by itself (app/check_line.py)."""
    from flask import current_app
    from .. import check_line
    from .. import game_check as gc
    from ..channel_tester import running_words, start_game_check
    from .channel_tests import busy_refusal, waiting_answer
    data = request.get_json(silent=True) or {}
    kwargs, why = gc.check_request(event_id, data)
    if kwargs is None:
        return jsonify({'error': why}), 400
    left_out = []
    refusal = start_game_check(current_app._get_current_object(), event_id, manual=True,
                               left_out=left_out, **kwargs)
    if refusal is not None:
        # Busy (the tester is held, or wanted soon) can wait in line (app/check_line.py,
        # dev/changelog/1900); anything else is a reason the check cannot run at all.
        if not refusal.busy:
            return jsonify({'error': refusal.words}), 409
        if not data.get('wait'):
            busy = running_words()
            if busy:
                return busy_refusal(busy)
            return busy_refusal(None, why=("A recording's check or a scheduled health check is due to "
                                           'start in the next few minutes and gets the tester first.'))
        return waiting_answer(running_words(), check_line.add_game(event_id, data))
    # Test selected: the picked channels the game's list left out, which the page names.
    return jsonify({'success': True, 'left_out': left_out})


@sports_bp.route('/sports/events/<int:event_id>/check')
def game_check_page(event_id):
    """A game's health check page (dev/changelog/1888, mockup 77): the way back to a running check
    of its channels, its Stop, and its results per channel, laid out as a channel group's page."""
    from datetime import datetime
    from .. import game_check_view
    from ..config import load_config
    from ..database import SportsEvent
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        abort(404)
    return render_template('sports_game_check.html',
                           **game_check_view.page_context(event, load_config(), datetime.utcnow()))


@sports_bp.route('/api/sports/events/<int:event_id>/check/rows')
def game_check_rows(event_id):
    """The check page's live refresh: its rows and its head, the shape the page first drew."""
    from datetime import datetime
    from .. import game_check_view
    from ..channel_tester import get_status
    from ..tester_view import with_live
    from ..config import load_config
    from ..database import SportsEvent
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return jsonify({'error': 'That game is no longer stored.'}), 404
    cfg, now = load_config(), datetime.utcnow()
    head = game_check_view.head(event, cfg, now)
    return jsonify({'success': True, **game_check_view.rows(event, cfg, now),
                    'pass': game_check_view.pass_json(head['pass']),
                    'counts': head['counts'], 'running': head['running'],
                    'recording_ids': head['recording_ids'], 'tester_status': with_live(get_status())})


@sports_bp.route('/api/sports/events/<int:event_id>/check/stop', methods=['POST'])
def stop_game_check(event_id):
    """Stop the check of this game's channels that holds the tester: a game check of it, or a
    recording's own check of it (game_check.runs_this_game(), the answer the page shows running
    by). Decided and flagged under the tester's lock, so a run that ended in between is never the
    one stopped. 409 when no check of this game is running. The walk ends at its next turn, the
    channel under test is cut off, and the pass says it was stopped."""
    from .. import game_check as gc
    from ..channel_tester import request_stop_if
    from ..database import SportsEvent
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return jsonify({'error': 'That game is no longer stored.'}), 404
    held = gc.held_recording_ids(event)
    stopped = request_stop_if(lambda kind, run_event, run_rec: gc.runs_this_game(kind, run_event, run_rec,
                                                                                 event.id, held))
    if not stopped:
        return jsonify({'error': f'No check of the channels carrying {sports_data.event_game_name(event)} '
                                 'is running.'}), 409
    return jsonify({'success': True})


def _channel_ids(raw) -> list:
    if not isinstance(raw, list):
        raise ValueError('channel_ids must be a list.')
    return [whole_number(i) for i in raw]


@sports_bp.route('/api/sports/events/<int:event_id>/remove-options')
def remove_options(event_id):
    """What the stop-using dialog needs to take channels off a game (static/js/avoid-channel.js,
    dev/changelog/1889): the game (its league, sport and the followed leagues of its sport), the
    named channels as provider streams with every account's copy, and the reasons it offers.
    `channel_ids` is a comma-separated list."""
    from ..database import SportsEvent
    event = db.session.get(SportsEvent, event_id)
    if event is None:
        return jsonify({'error': 'That game is no longer stored.'}), 404
    try:
        ids = [whole_number(x) for x in (request.args.get('channel_ids') or '').split(',') if x.strip()]
    except ValueError:
        return jsonify({'error': 'channel_ids must be numbers.'}), 400
    if not ids:
        return jsonify({'error': 'No channels were named.'}), 400
    streams = channel_avoids.streams_of(ids)
    if not streams:
        return jsonify({'error': 'Those channels are no longer stored.'}), 404
    game = channel_avoids.game_context(event)
    return jsonify({'success': True, 'game': game, 'streams': streams,
                    'keeps': channel_avoids.keep_options(channel_avoids.MODE_REMOVE, game),
                    'like_offered': channel_likeness.offered(event_id, ids),
                    'reasons': channel_avoids.reason_options(True)})


@sports_bp.route('/api/sports/events/<int:event_id>/remove', methods=['POST'])
def remove_channels(event_id):
    """Remove channels from a game, with why and how far (the listings dialog's Remove... and the
    game page's, dev/changelog/1889): `channel_ids` are the rows the dialog chose (every copy of
    a stream through `reach`), `keep` one of channel_avoids.KEEPS but Just this play, `reason` and
    `note` the dialog's Why, `like` its Skip channels like it (app/channel_likeness.py). One unit, then the matcher runs again."""
    from ..database import SportsEvent
    from ..db_utils import retry_on_locked
    from ..play_moves import like_too
    from ..scheduler import queue_sports_match
    data = request.get_json(silent=True) or {}
    try:
        ids = _channel_ids(data.get('channel_ids'))
    except (TypeError, ValueError):
        return jsonify({'error': 'channel_ids must be a list of numbers.'}), 400
    if not ids:
        return jsonify({'error': 'No channels were named.'}), 400
    if db.session.get(SportsEvent, event_id) is None:
        return jsonify({'error': 'That game is no longer stored.'}), 404
    choice, reach = data.get('keep'), data.get('reach')

    @retry_on_locked()
    def _remove_and_commit():
        event = db.session.get(SportsEvent, event_id)
        done = channel_avoids.act(choice, ids, reach, data.get('reason'), data.get('note'),
                                  channel_avoids.SOURCE_REMOVE, event=event,
                                  where=f'Remove on {sports_data.event_game_name(event)}',
                                  like=like_too(data, event_id, ids))
        db.session.commit()
        return done

    try:
        done = _remove_and_commit()
    except channel_avoids.AvoidRefused as exc:
        db.session.rollback()
        return jsonify({'error': exc.message}), exc.status
    queue_sports_match(reason='channels were removed from a game')
    log.info('Sports: game %d, %d channel(s) removed (%s, %s, %s): %d answer(s), %d adjusted, %d hidden',
             event_id, len(ids), choice, reach, data.get('reason'), len(done.answers), done.adjusted, done.hidden)
    return jsonify({'success': True, 'answer_ids': [a.id for a in done.answers], 'adjusted': done.adjusted,
                    'hidden': done.hidden, 'deferred': done.deferred, 'liked': done.liked})


@sports_bp.route('/api/channel-avoids/<int:avoid_id>/undo', methods=['POST'])
def undo_avoid(avoid_id):
    """Take back one answer that kept a channel off games (channel_avoids.undo()): the listings it
    rejected count again, then the matcher runs again."""
    from ..db_utils import retry_on_locked
    from ..scheduler import queue_sports_match

    @retry_on_locked()
    def _undo_and_commit():
        gone = channel_avoids.undo(avoid_id)
        if gone is None:
            db.session.rollback()
            return None
        db.session.commit()
        return gone.channel_id

    channel_id = _undo_and_commit()
    if channel_id is None:
        return jsonify({'error': 'That answer is no longer kept.'}), 404
    queue_sports_match(reason='an answer keeping a channel off games was undone')
    return jsonify({'success': True, 'channel_id': channel_id})


@sports_bp.route('/api/channel-avoids/take-back', methods=['POST'])
def take_back_setting():
    """Set back a -100 adjustment or a hide the stop-using dialog set, from the Sports page's Kept
    off tab (channel_avoids.take_back(), dev/changelog/2021): `kind` ('last' or 'hide') and
    `channel_ids`, the rows of the list's row. Only a row still holding what the dialog wrote is
    touched."""
    from ..db_utils import retry_on_locked
    data = request.get_json(silent=True) or {}
    ids = data.get('channel_ids')
    if not isinstance(ids, list) or not ids:
        return jsonify({'error': 'Say which channels.'}), 400

    @retry_on_locked()
    def _take_back_and_commit():
        taken = channel_avoids.take_back(data.get('kind'), ids)
        db.session.commit()
        return taken

    try:
        taken = _take_back_and_commit()
    except channel_avoids.AvoidRefused as exc:
        db.session.rollback()
        return jsonify({'error': exc.message}), exc.status
    log.info('Kept off: set back %s on %d channel(s) (%d changed since)', taken.kind, taken.count, taken.left)
    return jsonify({'success': True, 'message': taken.message, 'count': taken.count, 'left': taken.left})


@sports_bp.route('/api/sports/events/<int:event_id>/wrong', methods=['POST'])
def mark_wrong(event_id):
    """Undo a Wrong match made before answers were kept (`wrong: false`), or mark listings one
    (`wrong: true`). A listing an answer rejected comes back only through its answer's Undo
    (POST /api/channel-avoids/<id>/undo, dev/changelog/1889)."""
    data = request.get_json(silent=True) or {}
    try:
        ids = _ids(data.get('match_ids'))
    except (TypeError, ValueError):
        return jsonify({'error': 'match_ids must be a list of numbers.'}), 400
    if not ids:
        return jsonify({'error': 'No listings were named.'}), 400
    wrong = data.get('wrong', True)
    if not isinstance(wrong, bool):
        # A string "false" is truthy, and would mark the listings wrong when the caller meant to undo.
        return jsonify({'error': 'wrong must be true or false.'}), 400
    changed = sports_match.mark_wrong(event_id, ids, wrong)
    if changed is None:
        return jsonify({'error': 'That event is no longer stored.'}), 404
    return jsonify({'success': True, 'changed': changed})


@sports_bp.route('/api/sports/teams/<int:tsdb_id>/names', methods=['PUT'])
def set_team_names(tsdb_id):
    """The names a person adds for one team, beside TheSportsDB's own (design 6.2)."""
    data = request.get_json(silent=True) or {}
    names = data.get('names')
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return jsonify({'error': 'names must be a list of names.'}), 400
    try:
        saved = sports_match.set_team_names(tsdb_id, data['names'])
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if saved is None:
        return jsonify({'error': 'Team not found.'}), 404
    return jsonify({'success': True, 'names': saved})


@sports_bp.route('/api/sports/leagues/<int:league_id>/terms', methods=['PUT'])
def set_terms(league_id):
    """The names that mean this league in the guide (design 5.1)."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get('terms'), list):
        return jsonify({'error': 'terms must be a list.'}), 400
    try:
        saved = sports_match.set_terms(league_id, data['terms'])
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if saved is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    return jsonify({'success': True, 'terms': saved})


def _category_answer(league_id, rows_of):
    league = db.session.get(SportsLeague, league_id)
    if league is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    return jsonify({'success': True, **sports_view.category_dialog(rows_of(league), league)})


@sports_bp.route('/api/sports/leagues/<int:league_id>/categories/offer')
def category_offer(league_id):
    return _category_answer(league_id, sports_match.category_offer)


@sports_bp.route('/api/sports/leagues/<int:league_id>/categories/all')
def category_catalog(league_id):
    """Every category on every account, for the search under the offered ones."""
    return _category_answer(league_id, sports_match.category_catalog)


@sports_bp.route('/api/sports/leagues/<int:league_id>/categories', methods=['PUT'])
def change_categories(league_id):
    """Tie categories (`add`), untie them (`remove`), or set Replays only (`replay`: {name: bool})."""
    data = request.get_json(silent=True) or {}
    add, remove, replay = data.get('add') or [], data.get('remove') or [], data.get('replay') or {}
    if (not isinstance(add, list) or not isinstance(remove, list) or not isinstance(replay, dict)
            or not all(isinstance(n, str) for n in add + remove + list(replay))
            or not all(isinstance(v, bool) for v in replay.values())):
        return jsonify({'error': 'add and remove must be lists of names, replay a map of name to true or false.'}), 400
    added = sports_match.change_categories(league_id, add, remove, replay)
    if added is None:
        return jsonify({'error': 'That league no longer exists.'}), 404
    # What was newly tied, and which of those arrived with Replays only already on, so the page
    # can say what it switched on by itself.
    return jsonify({'success': True, 'added': [name for name, _replay in added],
                    'replay_on': [name for name, is_replay in added if is_replay]})
