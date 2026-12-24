import logging

from flask import Blueprint, render_template, request, jsonify

from .. import check_skip, db
from ..channel_tester import default_health_check_profile, global_test_settings
from ..config import load_config
from ..database import HealthCheckProfile, OnDemandTestJob
from ..db_utils import retry_on_locked
from ..profile_forms import (BOOL, INT, SKIP, TEXT, ProfileField, default_summary,
                             nullable_overrides, parse_profile_body, profile_payload)

log = logging.getLogger(__name__)

health_check_profiles_bp = Blueprint('health_check_profiles', __name__)

# Every editable field. Each label matches the
# field's on-screen label so a validation error reads the same on both sides. Every
# override here is nullable - blank means "inherit the channel_testing.* config value" -
# so none of them declares a blank_value. See app/profile_forms.py for what that means.
_FIELDS = (
    ProfileField('name', 'Name', TEXT, required=True),
    ProfileField('test_duration_seconds', 'Test duration', INT),
    ProfileField('wait_between_channels_seconds', 'Wait between channels', INT),
    ProfileField('screenshots_enabled', 'Capture screenshots', BOOL),
    ProfileField('connect_retries', 'Connect retries', INT),
    ProfileField('connect_timeout_seconds', 'Connect timeout', INT),
    ProfileField('connect_retry_delay_seconds', 'Retry delay', INT),
    ProfileField('skip_checked', 'Skip channels already checked', SKIP),
)


def _profile_payload(p):
    return profile_payload(p, _FIELDS)


def _read_profile_body():
    """(values, error) parsed from the JSON body. The modal runs the same checks before
    it submits, but this is the one that counts: presentation-layer validation is never
    the enforcement point (CLAUDE.md - enforcement lives server-side)."""
    return parse_profile_body(_FIELDS, request.get_json(silent=True) or {})


# The row shows what a profile CHANGES; anything it inherits is absent, and the globals
# are stated once under the list instead of once per row (dev/changelog/864). Labels are
# the ones the retired columns carried, so the words do not move for a returning user.
# Every field here is nullable, so unlike the recording profiles there is no NOT NULL
# column to append by hand.
_OVERRIDE_ROWS = (
    ('test_duration_seconds', 'Test duration', lambda v: f'{v}s'),
    ('wait_between_channels_seconds', 'Wait between', lambda v: f'{v}s'),
    ('screenshots_enabled', 'Screenshots', lambda v: 'On' if v else 'Off'),
    ('connect_retries', 'Connect retries', str),
    ('connect_timeout_seconds', 'Connect timeout', lambda v: f'{v}s'),
    ('connect_retry_delay_seconds', 'Retry delay', lambda v: f'{v}s'),
    # Blank skips nothing and follows no setting, so the Defaults card has no line for it.
    ('skip_checked', 'Skips channels', check_skip.which),
)


@health_check_profiles_bp.route('/health-check-profiles')
def health_check_profiles_list():
    profiles = HealthCheckProfile.query.order_by(HealthCheckProfile.name).all()
    job_counts = dict(
        db.session.query(OnDemandTestJob.profile_id, db.func.count(OnDemandTestJob.id))
        .filter(OnDemandTestJob.profile_id.isnot(None))
        .group_by(OnDemandTestJob.profile_id)
        .all()
    )
    cfg = load_config()
    global_ct = cfg.get('channel_testing', {})
    # The modal's "Default (N)" hints and the list's defaults line read the same dict, so the
    # two surfaces cannot disagree about what unset means: the numbers in Settings, never the
    # default profile's, which stands in only for a check that names no profile.
    defaults = global_test_settings(global_ct)
    default_profile = default_health_check_profile(global_ct)
    return render_template(
        'health_check_profiles.html',
        profiles=profiles,
        job_counts=job_counts,
        global_ct=global_ct,
        defaults=defaults,
        default_profile=default_profile,
        # Built here rather than in the template: the "did the user set this" test is
        # `is not None`, and a Jinja conditional written per field is where that quietly
        # becomes truthiness and starts hiding a profile's 0 or False
        # (app/profile_forms.py).
        overrides={p.id: nullable_overrides(p, _OVERRIDE_ROWS) for p in profiles},
        default_summary=default_summary(defaults, _OVERRIDE_ROWS),
        profiles_json=[_profile_payload(p) for p in profiles],
        game_check_uses=_game_check_uses(cfg),
    )


def _game_check_uses(cfg: dict) -> dict:
    """{profile id: [what runs on it]} for the checks of a game's channels: the checks before a game
    (dev/changelog/1840), the default in Settings and each league that chose a profile of its own,
    and the automatic health checks of a league or a team (app/game_auto_check.py), so the delete
    confirm can say what falls back. Two queries at most, for the leagues' and teams' names."""
    from ..database import SportsLeague, SportsTeam
    from ..game_check import settings
    from ..sports_times import Rules
    out = {}
    default = settings(cfg)['profile_id']
    if default is not None:
        out.setdefault(default, []).append("every league's check before a game")
    overrides = Rules(cfg).overrides()
    chosen = {tsdb: own['check_profile'] for tsdb, own in overrides.items()
              if isinstance(own.get('check_profile'), int)}
    autos = []    # (league tsdb id, team id or None, profile id)
    for tsdb, own in overrides.items():
        answer = own.get('auto_check')
        if isinstance(answer, dict) and isinstance(answer.get('profile'), int):
            autos.append((tsdb, None, answer['profile']))
        for team, answer in (own.get('team_checks') or {}).items():
            if isinstance(answer, dict) and isinstance(answer.get('profile'), int):
                autos.append((tsdb, team, answer['profile']))
    leagues = set(chosen) | {tsdb for tsdb, _t, _p in autos}
    names = {str(lg.tsdb_id): lg.name for lg in SportsLeague.query.filter(
        SportsLeague.tsdb_id.in_([int(k) for k in leagues if k.isdecimal()]))} if leagues else {}
    teams = {t for _l, t, _p in autos if t}
    team_names = dict(db.session.query(SportsTeam.tsdb_id, SportsTeam.full_name)
                      .filter(SportsTeam.tsdb_id.in_(teams)).all()) if teams else {}
    for tsdb, pid in sorted(chosen.items(), key=lambda kv: names.get(kv[0], kv[0]).lower()):
        out.setdefault(pid, []).append(f"{names.get(tsdb, 'a league')}'s check before a game")
    for tsdb, team, pid in sorted(autos, key=lambda a: (names.get(a[0], a[0]).lower(), a[1] or 0)):
        whose = team_names.get(team, f'team {team}') if team else names.get(tsdb, 'a league')
        out.setdefault(pid, []).append(f"{whose}'s automatic health check")
    return out


@health_check_profiles_bp.route('/api/health-check-profiles', methods=['POST'])
def create_health_check_profile():
    values, error = _read_profile_body()
    if error:
        return jsonify({'error': error}), 400

    @retry_on_locked()
    def _create_and_commit():
        profile = HealthCheckProfile(**values)
        db.session.add(profile)
        db.session.commit()
        return profile

    profile = _create_and_commit()
    return jsonify({'success': True, 'profile': _profile_payload(profile)})


@health_check_profiles_bp.route('/api/health-check-profiles/<int:profile_id>', methods=['PUT'])
def update_health_check_profile(profile_id):
    if db.session.get(HealthCheckProfile, profile_id) is None:
        return jsonify({'error': 'Profile not found'}), 404

    values, error = _read_profile_body()
    if error:
        return jsonify({'error': error}), 400

    @retry_on_locked()
    def _update_and_commit():
        # Re-fetched inside the closure, not captured outside it: a rolled-back retry
        # expires the instance's pending changes, so replaying setattr on a row fetched
        # before the retry would silently persist nothing (CLAUDE.md retry_on_locked).
        profile = db.session.get(HealthCheckProfile, profile_id)
        if profile is None:
            return None
        for field, value in values.items():
            setattr(profile, field, value)
        db.session.commit()
        return profile

    profile = _update_and_commit()
    if profile is None:
        return jsonify({'error': 'Profile not found'}), 404
    return jsonify({'success': True, 'profile': _profile_payload(profile)})


@health_check_profiles_bp.route('/api/health-check-profiles/<int:profile_id>', methods=['DELETE'])
def delete_health_check_profile(profile_id):
    profile = db.session.get(HealthCheckProfile, profile_id)
    if profile is None:
        return jsonify({'error': 'Profile not found'}), 404
    name = profile.name

    # Two separate commits (unlink references, then delete the row) each need their
    # own retry_on_locked closure - see CLAUDE.md's db.session.commit() rule: a retry
    # that re-ran both commits from one decorator could re-delete-and-recreate state
    # incorrectly if the second commit failed after the first already succeeded.
    @retry_on_locked()
    def _unlink_references():
        OnDemandTestJob.query.filter_by(profile_id=profile_id).update({'profile_id': None})
        db.session.commit()

    @retry_on_locked()
    def _delete_profile_row():
        p = db.session.get(HealthCheckProfile, profile_id)
        if p is not None:
            db.session.delete(p)
            db.session.commit()

    # The default profile, the game check's default and any league that chose it are cleared in
    # config.yaml, as a job's profile_id is below (dev/changelog/1840). First, and refusing the delete
    # when config.yaml cannot be written: a profile id left there would name the next profile made
    # with that id. Before the commits, since the config lock is never held across a database write.
    from ..game_check import forget_profile
    try:
        changed = forget_profile(profile_id)
    except OSError as exc:
        log.warning('Health check profile %s not deleted: config.yaml could not be updated: %s', name, exc)
        return jsonify({'error': f'"{name}" was not deleted: config.yaml, which names '
                                 f'it, could not be written ({exc}).'}), 500
    if changed:
        log.info('Health check profile %s being deleted: %s go back to the default', name, ' and '.join(changed))

    _unlink_references()
    _delete_profile_row()

    return jsonify({'success': True, 'name': name})
