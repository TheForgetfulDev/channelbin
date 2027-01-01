import json
import logging
import math
import os
import re
import signal
import subprocess
import threading
import time
import yaml
from datetime import datetime, timedelta
from io import BytesIO

from ruamel.yaml.error import YAMLError as RoundTripYAMLError
from sqlalchemy.exc import SQLAlchemyError
from flask import (Blueprint, render_template, request, redirect, url_for, flash,
                   jsonify, send_file, current_app, session)

from ..json_numbers import is_whole, whole_number
from .. import audio_language, db, health_bands, long_jobs, nav, output_feed, public_listener, themes
from ..config import (resolve_app_path, load_config, save_config, config_default, is_restart_needed, public_url, public_url_problem,
                      RESTART_REQUIRED_KEYS, set_nested, mask_config, redact_sensitive_diff_lines, _is_sensitive_path,
                      _load_config_file, config_write_lock, load_for_edit, changed_from_default,
                      check_config_text)
from ..database import (
    REC_STATUS_IN_PROGRESS, REC_STATUS_PAUSED, REC_STATUS_RETRYING,
    REC_STATUS_CONCATENATING, REC_STATUS_ANALYZING, REC_STATUS_CONVERTING,
    ACCOUNT_STATUS_SYNCING, OD_JOB_STATUS_RUNNING, RESTART_STARTING_SOON_MINUTES,
)
from ..accounts import (SPORTS_TEMPLATE_FIELDS, TEMPLATE_VARIABLES, _SPORTS_TOKEN_RE,
                        _TAG_TOKEN_RE, _names_a_program, has_sports_fields,
                        render_filename_template, tag_template_variables,
                        unmatched_sports_name)
from ..recorder import _safe_name, FINISHED_IMAGE_CHOICES
from ..normalize import AUDIO_CHANNELS_CHOICES, MAX_HEIGHT_CHOICES, VIDEO_CODECS
from ..postprocessor import VIDEO_ENCODERS
from .ai_mcp import KEY_MAX_FAILURES
from ..channel_search import PAGE_SIZE_OPTIONS, configured_page_size
from ..channel_tester import no_profile_label
from ..fmt_utils import plural
from ..long_jobs import long_job
from ..game_check import settings as game_check_settings
from ..alerts import (ALERT_TYPES, HIDDEN_FROM_NOTIFY, RETIRED_ALERT_TYPES, SEVERITY_CHIPS,
                      SEVERITY_ORDER, routing_row)
from ..notifications import (SERVICE_LABELS, SERVICE_URL_HINTS, dismiss_placeholder_url_alert,
                             dismiss_send_failure_alert)
from ..tz_utils import get_display_tz, format_local, to_local, to_naive_utc, parse_hhmm
from ..version import INSTANCE_ID, __version__

settings_bp = Blueprint('settings', __name__)
log = logging.getLogger(__name__)

# The /api/user-prefs key holding the Settings page's Basic/Advanced choice: true shows
# Advanced, anything else (including never chosen) shows Basic. Named once here - the
# route stamps the first paint from it and hands it to settings.js to write back, so the
# two cannot disagree on the spelling (DESIGN.md 15.9).
SETTINGS_VIEW_PREF = 'settings_show_advanced'
# The Notifications tab's Delivery list keeps its own Basic/Advanced choice ('"advanced"' or
# '"basic"', as the other Settings lists store theirs).
NOTIFY_VIEW_PREF = 'notifications_settings_view'

# The flask.* keys a Settings control writes. The rest are read once at startup, and a wrong
# port, host or secret key can leave the page unreachable or every session signed out, with
# no page left to undo it from - so they are changed in config.yaml, and this route refuses
# them whatever posts them (dev/changelog/1648).
GUI_FLASK_KEYS = frozenset({'flask.public_url', 'flask.behind_proxy', 'flask.trusted_proxies'})


def _page_size_choice(value):
    """`search.page_size` as the int it is stored as, or None when it is not on the menu. The
    select posts a string, and the raw YAML editor may hold either spelling."""
    if isinstance(value, bool):
        return None
    try:
        size = int(value)
    except (TypeError, ValueError):
        return None
    return size if size in PAGE_SIZE_OPTIONS else None


def _raw_yaml_problems(text):
    """`check_config_text()` plus the rules the field routes enforce, which the raw editor
    would otherwise walk around (enforcement lives server-side). The one answer both its
    Validate button and its Save give (dev/changelog/1044)."""
    data, problems = check_config_text(text)
    if data is None:
        return data, problems

    def refuse(path, message):
        problems.append({'severity': 'error', 'path': path, 'line': None, 'message': message})

    # The Security card disables the enable toggle client-side until a password exists. A
    # masked '********' still counts as "a password is set" - restore_masked_secrets()
    # resolves it to the stored hash inside save_config().
    auth_block = data.get('auth') if isinstance(data.get('auth'), dict) else {}
    if auth_block.get('enabled') and not str(auth_block.get('password_hash') or '').strip():
        refuse('auth.enabled', 'Cannot turn on the login gate with no password set - set one '
                               'from the Security card first.')
    testing = data.get('channel_testing') if isinstance(data.get('channel_testing'), dict) else {}
    window_block = testing.get('window') if isinstance(testing.get('window'), dict) else {}
    win_start, win_end = window_block.get('start'), window_block.get('end')
    try:
        for value in (win_start, win_end):
            if value is not None:
                parse_hhmm(value)
    except (TypeError, ValueError, AttributeError):
        refuse('channel_testing.window', 'start and end must be times like "01:30".')
    else:
        if win_start is not None and win_start == win_end:
            refuse('channel_testing.window', 'start and end cannot be the same time - a '
                                             'zero-length window would never run anything.')
    # dev/changelog/771: the same band validation as api_settings_field.
    bands_block = testing.get('health_bands')
    if isinstance(bands_block, dict):
        floors = dict(health_bands.DEFAULT_FLOORS)
        floors.update({k: v for k, v in bands_block.items() if k in floors})
        problem = health_bands.validate_floors(floors)
        if problem:
            refuse('channel_testing.health_bands', f'{problem}.')
    choosing = data.get('channel_choice') if isinstance(data.get('channel_choice'), dict) else {}
    if 'language' in choosing and not audio_language.is_choice(choosing['language']):
        refuse('channel_choice.language', 'Must be any, or a three-letter code from Settings, like eng.')
    if 'skip_like_marked' in choosing and not isinstance(choosing['skip_like_marked'], bool):
        refuse('channel_choice.skip_like_marked', 'Must be true or false.')
    failing = testing.get('failing_band')
    if failing is not None and failing not in health_bands.FAILING_VALUES:
        refuse('channel_testing.failing_band',
               'Must be one of ' + ', '.join(health_bands.FAILING_VALUES) + '.')
    # dev/changelog/1761: the public port, checked as api_settings_field checks it, so a raw
    # save can never put it on the web UI's port (the public port opens first at startup, and
    # the web UI could then not open its own).
    public_block = data.get('public') if isinstance(data.get('public'), dict) else {}
    if public_block.get('port') is not None:
        flask_block = data.get('flask') if isinstance(data.get('flask'), dict) else {}
        web = {'flask': {'port': flask_block.get('port') or config_default('flask.port')}}
        from ..public_listener import port_problem
        problem, _port = port_problem(public_block.get('port'), web)
        if problem:
            refuse('public.port', problem)
    if public_url_problem(public_block.get('url')):
        refuse('public.url', public_url_problem(public_block.get('url')))
    # A switch that is not true or false: YAML 1.2 reads `no` as a string, and only a real true
    # makes a service public (public_listener.service_public), so say so rather than guess.
    raw_integrations = data.get('integrations') if isinstance(data.get('integrations'), dict) else {}
    for service in public_listener.SERVICES:
        block = raw_integrations.get(service) if isinstance(raw_integrations.get(service), dict) else {}
        if 'public' in block and not isinstance(block['public'], bool):
            refuse(f'integrations.{service}.public', 'Must be true or false.')
    if 'behind_proxy' in public_block and not isinstance(public_block['behind_proxy'], bool):
        refuse('public.behind_proxy', 'Must be true or false.')
    flask_raw = data.get('flask') if isinstance(data.get('flask'), dict) else {}
    from ..proxy_trust import proxies_problem
    if proxies_problem(flask_raw.get('trusted_proxies')):
        refuse('flask.trusted_proxies', proxies_problem(flask_raw.get('trusted_proxies')))
    search = data.get('search') if isinstance(data.get('search'), dict) else {}
    page_size = search.get('page_size')
    if page_size is not None and _page_size_choice(page_size) is None:
        refuse('search.page_size',
               'Must be one of ' + ', '.join(map(str, PAGE_SIZE_OPTIONS)) + '.')
    return data, problems


@settings_bp.route('/api/settings/validate', methods=['POST'])
def api_settings_validate():
    """Check the raw editor's text without saving it. Body: {text}."""
    text = (request.get_json(silent=True) or {}).get('text')
    if not isinstance(text, str):
        return jsonify({'error': 'text is required'}), 400
    _, problems = _raw_yaml_problems(text)
    return jsonify({'success': True, 'problems': problems,
                    'valid': not any(p['severity'] == 'error' for p in problems)})


def _apply_sync_interval_change() -> str:
    """Move every account that follows sync.sync_interval_hours to the new interval, live.
    Returns the sentence that tells the user what it set off, or '' when nothing is about to
    sync. Syncs start five minutes apart, the spacing scheduler._find_safe_next_run keeps."""
    from ..scheduler import schedule_all_account_syncs
    late = schedule_all_account_syncs(current_app._get_current_object(),
                                      force_reschedule_defaults=True)
    if not late:
        return ''
    if late == 1:
        return '1 account is past the new interval, so it syncs in about a minute.'
    return (f'{late} accounts are past the new interval, so they sync now, about five minutes '
            'apart.')


def _after_switched_off(path: str, value) -> None:
    """What a switch going off ends, for every way a setting changes while the app runs (the
    field route, the raw editor and a restored backup): a play or an event stream left running would outlive the switch.
    Pause and rewind's settings, and the two switches for commercials, reach the plays that are
    running whichever way they changed."""
    if path.startswith('integrations.output_feed.rewind'):
        from .. import output_feed
        output_feed.rewind_refresh()
    if path in ('integrations.output_feed.find_commercials', 'integrations.output_feed.mute_commercials'):
        from ..commercials import live as commercials_live
        commercials_live.refresh()
    if value:
        return
    # Turning the feed off ends every IPTV player watching through it, by name: a relay left
    # running would go on holding a provider seat for a feature the user just switched off.
    if path == 'integrations.output_feed.enabled':
        from .. import output_feed
        ended = output_feed.stop_all(output_feed.REASON_DISABLED)
        if ended:
            log.info('Output feed turned off: ended %d viewer session(s)', ended)
    # Turning the player API off ends every paired TV's play and event stream. The TVs stay
    # paired (app/player_api.py).
    if path == 'integrations.player_api.enabled':
        from .. import player_api
        ended = player_api.turned_off()
        if ended:
            log.info('Player API turned off: its paired TVs\' plays ended (%d)', ended)
    # Switching the IPTV output off the public port ends its players' plays from there.
    if path == 'integrations.output_feed.public':
        from .. import output_feed
        ended = output_feed.turned_private()
        if ended:
            log.info('IPTV output switched off the public port: the plays that came in there '
                     'ended (%d)', ended)
    # Switching ChannelBin TV off the public port ends what came in there (dev/changelog/2307).
    if path == 'integrations.player_api.public':
        from .. import player_api
        ended = player_api.turned_private()
        if ended:
            log.info('ChannelBin TV switched off the public port: the plays that came in there '
                     'ended (%d)', ended)


def _save_raw_yaml(data):
    """save_config() and the side effects a changed key needs; returns the flash text."""
    changed = save_config(data)
    sync_note = ''
    if any(path == 'sync.sync_interval_hours' for path, _, _ in changed):
        sync_note = _apply_sync_interval_change()
    if any(path.startswith('auth.') for path, _, _ in changed):
        from ..auth import refresh_auth
        refresh_auth(current_app._get_current_object())
    from ..toolchain import TOOLCHAIN_CONFIG_KEYS
    if any(path in TOOLCHAIN_CONFIG_KEYS for path, _, _ in changed):
        from ..toolchain import report_tool_state
        report_tool_state(source='settings')
    if any(path == 'search.tag_id_cache_enabled' for path, _, _ in changed):
        from ..channel_search import clear_tag_channel_ids_cache
        clear_tag_channel_ids_cache()
    if any(path == 'search.standing_breakdown_cache_ttl_seconds' for path, _, _ in changed):
        from ..channel_search import clear_standing_breakdown_cache
        clear_standing_breakdown_cache()
    if any(path == 'recording.logo_cache.enabled' for path, _, _ in changed):
        from ..scheduler import apply_logo_cache_schedule
        apply_logo_cache_schedule()
    for path, _old, new in changed:
        _after_switched_off(path, new)
    if not changed:
        return 'No changes detected.'
    _clear_unconfigured_storage_alerts(load_config())
    gpu = _refresh_gpu_after_save(changed)
    gpu_note = f' {_gpu_trial_sentence(gpu)}' if gpu else ''
    if sync_note:
        gpu_note = f' {sync_note}{gpu_note}'
    if any(path in RESTART_REQUIRED_KEYS for path, _, _ in changed):
        return ('Settings saved. Restart the service for all changes to take effect.'
                + gpu_note)
    return 'Settings saved.' + gpu_note


def _clear_unconfigured_storage_alerts(cfg):
    """After a save, take down the alert of any folder `cfg` (the saved config) no longer
    uses, rather than leaving it for the next storage check up to five minutes later
    (dev/changelog/1361). Called outside the config lock: it commits to the database."""
    from ..storage_dirs import clear_unconfigured_path_alerts
    clear_unconfigured_path_alerts(cfg, current_app.config.get('CAPTURE_LOG_DIR'))


def _refresh_gpu_after_save(changed):
    """Re-answer the GPU Readiness lines when a save moved a key they read, and return the
    gpu_encoder Result while the GPU encoder is on (None otherwise, or when nothing it reads
    changed). Runs the trial inline, after save_config() has returned and outside the config
    lock, so the page can say whether the GPU works in the same response - one second
    normally, bounded by the trial's own deadline (dev/changelog/1127)."""
    from ..readiness import GPU_CONFIG_KEYS, refresh_gpu_checks
    if not any(p in GPU_CONFIG_KEYS for p, _, _ in changed):
        return None
    return refresh_gpu_checks(load_config())


def _gpu_trial_sentence(result):
    from ..readiness import READY
    if result.status == READY:
        return f'GPU encoder test passed: {result.found}.'
    return f'GPU encoder test failed, so conversions will use the CPU: {result.found}'


@settings_bp.route('/settings', methods=['GET', 'POST'])
def settings():
    if request.method == 'GET':
        return _render_settings()
    raw = request.form.get('config_yaml', '')
    data, problems = _raw_yaml_problems(raw)
    if any(p['severity'] == 'error' for p in problems):
        # Rendered, not redirected: a redirect reloads the editor from disk and throws away
        # everything the user typed.
        flash('config.yaml was not saved - see the problems under the editor.', 'error')
        return _render_settings(yaml_text=raw, yaml_problems=problems), 400
    try:
        message = _save_raw_yaml(data)
    except (OSError, yaml.YAMLError, RoundTripYAMLError) as exc:
        log.error('Settings: saving config.yaml from the raw editor failed: %s', exc)
        flash(f'config.yaml could not be written: {exc}', 'error')
        return _render_settings(yaml_text=raw), 500
    warnings = sum(1 for p in problems if p['severity'] == 'warning')
    if warnings:
        message += f' {warnings} {plural(warnings, "warning")} - press Validate to see them.'
    flash(message, 'success')
    return redirect(url_for('settings.settings'))


def _render_settings(yaml_text=None, yaml_problems=None):
    """The Settings page. `yaml_text` puts the raw editor back on text that was not saved,
    with the config.yaml tab open and `yaml_problems` listed under it."""
    # Mask sensitive leaves on both render paths - the individual field widgets and the raw
    # YAML editor dump. The masked value round-trips back to the stored secret on save.
    unmasked_cfg = load_config()
    cfg = mask_config(unmasked_cfg)
    cfg_yaml = (yaml_text if yaml_text is not None
                else yaml.dump(cfg, default_flow_style=False, sort_keys=False))
    # Coerced rather than read raw: a config written before _m014 still holds a boolean
    # here, and the select must land on the equivalent mode instead of no option at all.
    from ..accounts import NORM_DISABLED, NORM_MODES, coerce_normalization_mode
    from zoneinfo import available_timezones
    timezone_options = [(tz, tz) for tz in sorted(available_timezones())]

    # "Is my maintenance window big enough?" - the heaviest day's booked total against the
    # window length. Window bounds/duration are not secret, so the unmasked cfg is fine here.
    from ..check_window import window_plan
    from ..fmt_utils import fmt_duration_hm, fmt_duration_phrase
    from .channel_tests import _RECUR_DAY_LABELS
    plan = window_plan(unmasked_cfg.get('channel_testing', {}))
    booked_days = [(d, plan['days'][d]) for d in range(1, 8) if plan['days'][d]['checks']]
    window_capacity_line = None
    if booked_days:
        heaviest_day, heaviest = max(booked_days, key=lambda kv: kv[1]['total_seconds'])
        window_capacity_line = (
            f"Booked: heaviest day is {_RECUR_DAY_LABELS[heaviest_day]} at "
            f"{fmt_duration_phrase(heaviest['total_seconds'])} of {fmt_duration_hm(plan['window_seconds'])}."
        )
        if heaviest['total_seconds'] > plan['window_seconds']:
            over_count = len(heaviest['checks'])
            window_capacity_line += (
                f" {over_count} {plural(over_count, 'check')} may not finish."
            )

    # Server-rendered so the page paints in the saved view instead of flashing the other
    # one first. One row, one query - it does not grow with anything.
    from ..database import db, UserPref
    view_pref = db.session.get(UserPref, SETTINGS_VIEW_PREF)
    show_advanced = bool(view_pref and view_pref.value and json.loads(view_pref.value) is True)

    return render_template(
        'settings.html', cfg=cfg, cfg_yaml=cfg_yaml,
        yaml_open=yaml_text is not None, yaml_problems=yaml_problems or [],
        show_advanced=show_advanced, view_pref_key=SETTINGS_VIEW_PREF,
        # Paths only - the unmasked config is compared, but no value leaves this line.
        changed_paths=set(changed_from_default(unmasked_cfg)),
        restart_needed=is_restart_needed(),
        norm_mode_options=[(value, label) for value, label, _ex in NORM_MODES],
        norm_mode_value=(coerce_normalization_mode(cfg.get('sync', {}).get('url_normalization'))
                         or NORM_DISABLED),
        window_capacity_line=window_capacity_line,
        page_size_options=[(n, str(n)) for n in PAGE_SIZE_OPTIONS],
        page_size_value=configured_page_size(unmasked_cfg),
        timezone_options=timezone_options,
        # The Default: lines of Display's two rows that are no config.yaml setting.
        default_theme_name=themes.SYSTEM_NAME,
        default_tab_names=nav.slot_names(nav.tab_choice(None)),
        feed_has_login=output_feed.has_login(),
        feed_held_seats_lines=[f'{a}: {n}' for a, n in sorted(
            output_feed.held_seats_map(
                (unmasked_cfg.get('integrations') or {}).get('output_feed') or {}).items())],
        suggested_public_port=public_listener.SUGGESTED_PUBLIC_PORT,
        mcp_key_max_failures=KEY_MAX_FAILURES,
        language_options=audio_language.options(),
        default_profile_options=_profile_options(
            unmasked_cfg.get('channel_testing', {}).get('default_profile_id'), 'None: use the numbers below'),
        game_check_profile_options=_profile_options(
            game_check_settings(unmasked_cfg)['profile_id'], no_profile_label(unmasked_cfg.get('channel_testing', {}))),
    )


def _profile_options(stored, none_label: str) -> list:
    """[(value, label)] for a setting that names a health check profile: no profile, then every
    profile (dev/changelog/1840), and the `stored` one named as deleted when no profile has its id
    any more, so the row does not quietly show no profile. One query."""
    from ..database import HealthCheckProfile
    out = [('', none_label)] + [
        (str(p.id), p.name) for p in HealthCheckProfile.query.order_by(HealthCheckProfile.name)]
    if stored is not None and str(stored) not in {v for v, _ in out}:
        out.append((str(stored), 'A deleted profile (checks run without it)'))
    return out


# ---------------------------------------------------------------------------
# GUI settings API
# ---------------------------------------------------------------------------

@settings_bp.route('/api/settings')
def api_settings_get():
    """Return current merged config as JSON, with sensitive leaves masked."""
    return jsonify(mask_config(load_config()))


@settings_bp.route('/api/settings/proxy-check')
def api_settings_proxy_check():
    """What this request arrived with from a reverse proxy, for the check beside the
    "The web UI is behind a reverse proxy" switch. Read-only, and only the proxy headers are echoed.
    `?probe=1` says the page planted output_feed_view.PROXY_PROBE_ADDRESS in
    X-Forwarded-For; static/js/settings.js asks once without it and once with it."""
    from .. import output_feed_view
    from .. import proxy_trust
    facts = output_feed_view.proxy_check(request.environ, request.args.get('probe') == '1')
    policy = proxy_trust.wired(current_app)
    return jsonify({'success': True, **facts,
                    'configured': bool((load_config().get('flask') or {}).get('behind_proxy')),
                    'wired': policy.web,
                    # The address the proxy (or, with none, the browser) connected from, and
                    # whether "Reverse proxy addresses" would believe it.
                    'peer': facts['direct']['client'],
                    'list_set': bool(policy.networks),
                    'listed': policy.listed(facts['direct']['client'] or ''),
                    # The list was saved and this process still runs the old one.
                    'list_restart': proxy_trust.policy_from(load_config()).networks != policy.networks,
                    'planted': output_feed_view.PROXY_PROBE_ADDRESS})


# Written only by app/routes/ai_mcp_page.py, whose routes check a key exists before the
# switch goes on, turn the switch off with the last key and write the page's History
# (dev/changelog/1815). A save here would skip all three.
MCP_PAGE_LEAVES = ('integrations.mcp.enabled', 'integrations.mcp.api_key_hash',
                   'integrations.mcp.api_key_scope', 'integrations.mcp.tools_off')


def _number_setting(path, value):
    """(value, problem) for a setting whose default is a number: an emptied number box is
    refused, never stored as null, and typed text that reads as a number is stored as one.

    Every number setting has a number default, and its readers index it and do arithmetic on
    it (`app/watchdog.py` reads the stall and failure thresholds raw), so a null stored under
    a "Saved" toast stopped them at their next read (dev/docs/BUGS.md 2026-12-23,
    dev/changelog/2256). A setting whose default is None (a profile id, say) is not a number
    setting and keeps its own handling."""
    try:
        default = config_default(path)
    except KeyError:
        return value, None
    if isinstance(default, bool) or not isinstance(default, (int, float)):
        return value, None
    refused = (None, 'Enter a number: this setting cannot be left empty.')
    if value is None or isinstance(value, bool):
        return refused
    if isinstance(value, (int, float)):
        return (value, None) if math.isfinite(value) else (None, 'Enter a number.')
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if re.fullmatch(r'-?\d+', text):
            return int(text), None
        try:
            number = float(text)
        except ValueError:
            return None, 'Enter a number.'
        if not math.isfinite(number):
            return None, 'Enter a number.'
        # A fraction typed for a whole-number setting goes on as typed, so the paths that
        # take a whole number only still refuse it rather than have it cut short here.
        return (number, None) if isinstance(default, float) else (value, None)
    return refused


@settings_bp.route('/api/settings/field', methods=['POST'])
def api_settings_field():
    """Save a single config field. Body: {path, value}."""
    data = request.get_json(silent=True) or {}
    if data.get('path') == 'integrations.output_feed.find_commercials' and data.get('value') is True:
        return _switch_on_finding_commercials()
    return _save_field()


@long_job('Downloading the commercial detector\'s image model, in MB')
def _switch_on_finding_commercials():
    """The switch goes on only once the detector can run, which may take a download first."""
    from ..commercials import live as commercials_live
    problem = commercials_live.switch_on_problem(
        lambda so_far, whole: long_jobs.report(done=so_far // 10 ** 6, total=whole // 10 ** 6))
    if problem:
        return jsonify({'error': f'Looking for commercials stays off. {problem}'}), 400
    return _save_field()


def _save_field():
    """The save itself, of the request's {path, value}."""
    data = request.get_json(silent=True) or {}
    path = data.get('path', '')
    value = data.get('value')

    if not path:
        return jsonify({'error': 'Missing path'}), 400
    if (path == 'flask' or path.startswith('flask.')) and path not in GUI_FLASK_KEYS:
        return jsonify({'error': f'{path} is changed in config.yaml only'}), 400
    if path in MCP_PAGE_LEAVES:
        return jsonify({'error': 'The MCP server is turned on and off, and its key made, on '
                                 'the AI MCP page.'}), 400
    if path == 'flask.behind_proxy' and not isinstance(value, bool):
        return jsonify({'error': 'Say whether ChannelBin is behind a reverse proxy'}), 400
    if path == 'flask.trusted_proxies':
        from ..proxy_trust import proxies_problem
        value = [str(v).strip() for v in (value or []) if str(v).strip()] if isinstance(
            value, (list, tuple)) else value
        problem = proxies_problem(value)
        if problem:
            return jsonify({'error': problem}), 400
    if path in ('channel_testing.game_check.profile_id', 'channel_testing.default_profile_id'):
        # '' is no profile, anything else a profile's id that must still exist
        # (dev/changelog/1840). The page's select sends a numeric choice as a number.
        if is_whole(value) and value >= 0:
            value = str(value)
        if value in ('', None):
            value = None
        elif isinstance(value, str) and value.strip().isdecimal():
            from ..database import HealthCheckProfile
            value = int(value.strip())
            if db.session.get(HealthCheckProfile, value) is None:
                return jsonify({'error': 'That health check profile no longer exists.'}), 400
        else:
            return jsonify({'error': 'Choose a health check profile from the list.'}), 400

    value, problem = _number_setting(path, value)
    if problem:
        return jsonify({'error': problem}), 400

    # These new numeric settings drive supervised-conversion loops/timeouts; a negative or
    # absurd value would misbehave. Coerce to a non-negative int, and cap the poll interval
    # so the UI stays live. (General settings validation is otherwise pre-existing-absent.)
    _numeric_clamps = {
        'recording.post_process.max_restart_attempts': (0, None),
        # A wait cap of 0 would retry in a tight loop against a dead stream.
        'watchdog.dead_stream_retry_max_delay_minutes': (1, None),
        # Floor of 1, not 0: this one is never a disable switch. A 0 would kill every
        # conversion on its first poll, before ffmpeg could possibly have muxed anything.
        'recording.post_process.pre_output_timeout_seconds': (1, None),
        'recording.post_process.stall_seconds': (0, None),
        # Same split as the conversion pair above: the pre-output budget is never a disable
        # switch (a 0 would kill every join on its first poll), the stall budget is.
        'ffmpeg.concat_pre_output_timeout_seconds': (1, None),
        'ffmpeg.concat_stall_seconds': (0, None),
        # 0 disables the read timeout entirely; a negative one would be emitted as a
        # negative microsecond count, which ffmpeg reads as "no timeout" on some builds
        # and rejects on others.
        'ffmpeg.read_timeout_seconds': (0, None),
        'recording.post_process.progress_interval_seconds': (1, 60),
        # 0 is a real answer here - the program's own first moment - so no floor above it.
        'recording.live_thumbnail.poster_frame_offset_seconds': (0, None),
        # 0 would grab the same frame on every try.
        'recording.live_thumbnail.poster_frame_retry_step_seconds': (1, None),
        'recording.post_process.video_crf': (0, 51),
        'recording.post_process.vaapi_qp': (0, 51),
        'recording.post_process.vaapi_hevc_qp': (0, 51),
        # Per stereo pair since dev/changelog/1184: a 5.1 source gets three times this.
        'recording.post_process.audio_bitrate_kbps': (32, 320),
        'channel_testing.window.dispatch_interval_minutes': (1, None),
        # A pass that wants no working channel, or may make no check, is the switch turned off.
        'channel_testing.game_check.passing_wanted': (1, None),
        'channel_testing.game_check.max_checks': (1, None),
        'channel_testing.game_check.lead_minutes': (1, None),
        'sports_data.call_spacing_seconds': (8, None),  # sports_data.MIN_WAIT_SECONDS
        'sports_data.call_jitter_seconds': (0, None),
        'sports_data.horizon_days': (1, 90),
        'sports_data.history_keep_days': (1, None),
        'sports_data.espn_call_spacing_seconds': (1, 3600),
    }
    if path in _numeric_clamps:
        lo, hi = _numeric_clamps[path]
        try:
            value = int(value)
        except (TypeError, ValueError):
            return jsonify({'error': 'Value must be a whole number'}), 400
        value = max(lo, value)
        if hi is not None:
            value = min(hi, value)

    # Same shape as _numeric_clamps above, for the one setting that is legitimately
    # fractional (recording.post_process.collision_lookahead_multiplier - "2" means 2x
    # realtime, "0.5" means half).
    _float_clamps = {
        'recording.post_process.collision_lookahead_multiplier': (0.1, None),
    }
    if path in _float_clamps:
        lo, hi = _float_clamps[path]
        try:
            value = float(value)
        except (TypeError, ValueError):
            return jsonify({'error': 'Value must be a number'}), 400
        value = max(lo, value)
        if hi is not None:
            value = min(hi, value)

    # load → validate → mutate → save is ONE unit under config.yaml's write lock, the same
    # whole-read-modify-write rule retry_on_locked applies to DB commits. save_config()
    # writes whatever it is handed, so two of these routes in flight (settings.js saves per
    # field, against a threaded server) would otherwise each merge onto the same stale
    # snapshot and the second write would silently drop the first field
    # (dev/docs/BUGS.md 2026-08-15 @ 05:32:07 PM ET).
    #
    # Two dicts, two jobs (load_for_edit): validate against `cfg`, the effective config,
    # because a value the user has never set exists only as a default - but write the leaf
    # into `file_cfg`, the raw config.yaml, so the save persists what was chosen rather than
    # freezing today's defaults into the file (dev/changelog/727).
    with config_write_lock:
        cfg, file_cfg = load_for_edit()

        if path in ('sports_data.call_spacing_seconds', 'sports_data.call_jitter_seconds'):
            from ..sports_data import pace_error
            pace = dict(cfg.get('sports_data') or {}, **{path.split('.')[1]: value})
            refused = pace_error(pace.get('call_spacing_seconds', 10), pace.get('call_jitter_seconds', 2))
            if refused:
                return jsonify({'error': refused}), 400

        # end < start is valid (the window crosses midnight, per app/check_window.py) - only a
        # zero-length window (start == end) is rejected, since it would never run anything.
        if path in ('channel_testing.window.start', 'channel_testing.window.end'):
            try:
                parse_hhmm(value)
            except ValueError:
                return jsonify({'error': 'Time must be in HH:MM format'}), 400
            window_cfg = cfg.get('channel_testing', {}).get('window', {})
            other_key = 'end' if path.endswith('.start') else 'start'
            if window_cfg.get(other_key) == value:
                return jsonify({'error': 'Start and end time cannot be the same - a '
                                         'zero-length window would never run anything'}), 400

        # The three band cut points are one setting saved as three fields, so each save has
        # to be judged against the OTHER two as they currently stand - a lone "good: 95"
        # that crosses the Great floor is what makes the scale unreadable, and the value
        # itself is fine in isolation. Rejected rather than repaired: a silently-corrected
        # cut point leaves the settings page showing one number and every badge using
        # another (dev/changelog/771).
        if path.startswith('channel_testing.health_bands.'):
            key = path.rsplit('.', 1)[1]
            try:
                value = int(value)
            except (TypeError, ValueError):
                return jsonify({'error': 'Value must be a whole number'}), 400
            floors = dict(health_bands.DEFAULT_FLOORS)
            floors.update({k: v for k, v in
                           (cfg.get('channel_testing', {}).get('health_bands') or {}).items()
                           if k in floors and isinstance(v, int)})
            floors[key] = value
            problem = health_bands.validate_floors(floors)
            if problem:
                return jsonify({'error': f'Health band cut points: {problem}'}), 400

        # The two disk thresholds are one setting saved as two fields, judged against each
        # other as they stand, the way the health band cut points are (dev/changelog/2257).
        if path in ('display.disk_amber_percent', 'display.disk_red_percent'):
            from .system import disk_limits, disk_limits_problem
            amber, red = disk_limits(cfg)
            if path.endswith('amber_percent'):
                amber = value
            else:
                red = value
            problem = disk_limits_problem(amber, red)
            if problem:
                return jsonify({'error': problem}), 400

        # The host check job branches on this by name; a third value would be looked up
        # only, with a warning, rather than doing what the person chose (app/host_checks.py).
        if path == 'hosts.scheduled_check':
            if value not in ('lookup', 'full'):
                return jsonify({'error': 'Pick one of lookup, full'}), 400
        # The gap between two host checks is what keeps a reseller from seeing its hosts
        # tested in a burst (app/host_checks.py); under 10 seconds it no longer does that.
        if path == 'hosts.check_spacing_seconds':
            try:
                value = int(value)
            except (TypeError, ValueError):
                return jsonify({'error': 'Value must be a whole number'}), 400
            if value < 10:
                return jsonify({'error': 'Time between host checks must be at least 10 seconds'}), 400

        if path == 'channel_choice.language' and not audio_language.is_choice(value):
            return jsonify({'error': 'Pick one of the languages listed, or Any language'}), 400
        if path == 'channel_choice.skip_like_marked' and not isinstance(value, bool):
            return jsonify({'error': 'Must be on or off'}), 400
        if path == 'channel_testing.failing_band':
            if value not in health_bands.FAILING_VALUES:
                return jsonify({'error': 'Unknown band - pick one of '
                                         + ', '.join(health_bands.FAILING_VALUES)}), 400

        # Enforcement lives server-side: the page offers a two-option select, and a third
        # value stored here would reach a branch chain that names both real states and
        # would silently render as one of them.
        if path == 'recording.live_thumbnail.finished_image':
            if value not in FINISHED_IMAGE_CHOICES:
                return jsonify({'error': 'Pick one of '
                                         + ', '.join(FINISHED_IMAGE_CHOICES)}), 400

        # Same rule as the finished-image choice above: the postprocessor branches on this
        # value by name, and an unknown one would be re-encoded in software with a warning
        # rather than doing what the person thought they chose.
        if path == 'recording.post_process.video_encoder':
            if value not in VIDEO_ENCODERS:
                return jsonify({'error': 'Pick one of ' + ', '.join(VIDEO_ENCODERS)}), 400
        if path == 'recording.post_process.video_codec':
            if value not in VIDEO_CODECS:
                return jsonify({'error': 'Pick one of ' + ', '.join(VIDEO_CODECS)}), 400
        if path == 'recording.post_process.audio_channels':
            if value not in AUDIO_CHANNELS_CHOICES:
                return jsonify({'error': 'Pick one of '
                                         + ', '.join(AUDIO_CHANNELS_CHOICES)}), 400
        # A select posts a string; the postprocessor compares a number.
        if path == 'recording.post_process.max_height':
            try:
                value = int(value)
            except (TypeError, ValueError):
                value = None
            if value not in MAX_HEIGHT_CHOICES:
                return jsonify({'error': 'Pick one of '
                                         + ', '.join(map(str, MAX_HEIGHT_CHOICES))}), 400

        if path == 'flask.public_url':
            value = str(value or '').strip()
            problem = public_url_problem(value)
            if problem:
                return jsonify({'error': problem}), 400

        if path == 'search.page_size':
            value = _page_size_choice(value)
            if value is None:
                return jsonify({'error': 'Rows per page must be one of '
                                         + ', '.join(map(str, PAGE_SIZE_OPTIONS))}), 400

        # Enforcement lives server-side (CLAUDE.md): the Integrations card disables this
        # toggle client-side until a key exists, but the route must refuse it too. Unlike
        # auth.enabled below, disabling does NOT clear the stored key hash - the Home
        # Assistant integration keeps the plaintext key in its own config, and re-enabling
        # later should keep working with it rather than forcing a fresh key every time.
        if path == 'integrations.home_assistant.enabled' and value:
            existing_key_hash = (cfg.get('integrations', {}).get('home_assistant', {})
                                 .get('api_key_hash') or '').strip()
            if not existing_key_hash:
                return jsonify({'error': 'Generate an API key before enabling the Home '
                                         'Assistant integration'}), 400

        # The output feed (app/output_feed.py). Same server-side shape as the Home Assistant
        # gate above: the switch is disabled on the page until a login exists, and the route
        # refuses it too. The reserve must fit the ring whichever of the two moved, and held
        # seats are typed as `account_id: seats` lines and stored as the map the model reads
        # (DESIGN-output-feed.md 9).
        if path.startswith('integrations.output_feed.'):
            from .. import output_feed
            feed_cfg = cfg.get('integrations', {}).get('output_feed', {})
            leaf = path[len('integrations.output_feed.'):]
            if leaf == 'enabled' and value:
                if not output_feed.has_login():
                    return jsonify({'error': 'Add a login on the IPTV Output page before turning '
                                             'the IPTV output on'}), 400
            if leaf == 'mode' and value not in output_feed.MODES:
                return jsonify({'error': 'Pick one of ' + ', '.join(output_feed.MODES)}), 400
            if leaf in ('username', 'password'):
                # The logins are rows on the IPTV Output page, not settings: a leaf saved here
                # would be moved into a login at the next start (dev/changelog/1781).
                return jsonify({'error': 'IPTV output logins are added and changed on the IPTV '
                                         'Output page'}), 400
            if leaf in output_feed.SETTING_BOUNDS:
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    return jsonify({'error': 'Value must be a whole number'}), 400
                low, high = output_feed.SETTING_BOUNDS[leaf]
                value = min(high, max(low, value))
            if leaf in ('rewind', 'find_commercials', 'mute_commercials') and not isinstance(value, bool):
                return jsonify({'error': 'The switch takes true or false.'}), 400
            if leaf == 'rewind_minutes':
                # A length a person picks: a default and an estimate, no ceiling.
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    value = 0
                if value < 1:
                    return jsonify({'error': 'Enter how many minutes to keep, 1 or more.'}), 400
            if leaf == 'rewind_dir':
                value = str(value or '').strip()
                if value and not os.path.isdir(resolve_app_path(value)):
                    return jsonify({'error': f'ChannelBin cannot see a folder at {value}. In Docker it has '
                                             'to be a folder inside the container.'}), 400
            if leaf in ('buffer_mb', 'reserve_seconds'):
                trial = dict(feed_cfg, **{leaf: value})
                if not output_feed.reserve_fits(trial):
                    return jsonify({'error': (
                        f'A {trial["buffer_mb"]} MB buffer cannot hold {trial["reserve_seconds"]} '
                        f'seconds of reserve - at most '
                        f'{output_feed.max_reserve_seconds(trial["buffer_mb"])} seconds fits '
                        f'(about 1 MB per second at a typical HD bitrate, with room to spare). '
                        f'Lower the reserve or raise the buffer.')}), 400
            if leaf == 'accounts':
                ids = []
                for raw in (value or []):
                    try:
                        ids.append(int(str(raw).strip()))
                    except ValueError:
                        return jsonify({'error': f'"{raw}" is not an account id - one whole '
                                                 f'number per line'}), 400
                value = ids
            if leaf == 'held_seats':
                held = {}
                for raw in (value or []):
                    account_id, sep, seats = str(raw).partition(':')
                    try:
                        if not sep:
                            raise ValueError
                        held[str(int(account_id.strip()))] = max(0, int(seats.strip()))
                    except ValueError:
                        return jsonify({'error': f'"{raw}" is not "account id: seats" - one '
                                                 f'pair per line, like 2: 1'}), 400
                problem = output_feed.held_seats_problem(held, cfg)
                if problem:
                    return jsonify({'error': problem}), 400
                value = held

        # The public port (app/public_listener.py, dev/changelog/1761) and each service's switch
        # for answering on it. A service switch is a plain yes or no, read per request.
        if path in ('integrations.output_feed.public', 'integrations.mcp.public',
                    'integrations.player_api.public'):
            if not isinstance(value, bool):
                return jsonify({'error': 'Say whether it answers on the public port'}), 400
        if path == 'public.port':
            from ..public_listener import port_problem
            problem, value = port_problem(value, cfg)
            if problem:
                return jsonify({'error': problem}), 400
        if path == 'public.behind_proxy' and not isinstance(value, bool):
            return jsonify({'error': 'Say whether the public port is behind a reverse '
                                     'proxy'}), 400
        if path == 'public.host':
            # Where the public port listens, like flask.host: changed in config.yaml only.
            return jsonify({'error': f'{path} is changed in config.yaml only'}), 400
        if path == 'public.url':
            value = str(value or '').strip()
            problem = public_url_problem(value)
            if problem:
                return jsonify({'error': problem}), 400

        # Enforcement lives server-side (CLAUDE.md): the Security card disables this toggle
        # client-side until a password exists, but the route must refuse it too.
        if path == 'auth.enabled':
            existing_hash = (cfg.get('auth', {}).get('password_hash') or '').strip()
            if value:
                if not existing_hash:
                    return jsonify({'error': 'Set a password before enabling the login gate'}), 400
            elif existing_hash:
                # Disabling clears the stored password too, so re-enabling later always starts
                # from a fresh password instead of trapping the user behind a "current password"
                # they picked once for testing and never wrote down (2026-08-06).
                from ..auth import gate_active
                if gate_active(cfg.get('auth') or {}):
                    from werkzeug.security import check_password_hash
                    current_password = data.get('current_password') or ''
                    if not current_password or not check_password_hash(existing_hash, current_password):
                        return jsonify({'error': 'Current password is incorrect'}), 400
                set_nested(file_cfg, 'auth.password_hash', '')

        set_nested(file_cfg, path, value)
        changed = save_config(file_cfg)
        # Read back under the same lock, so the answer describes this save and not one that
        # landed after it. The page marks a changed row from it, so setting a field back to
        # its default clears the mark without a reload.
        saved_cfg = load_config()
        still_changed = path in changed_from_default(saved_cfg)

    needs_restart = any(p in RESTART_REQUIRED_KEYS for p, _, _ in changed)

    if any(p.startswith('auth.') for p, _, _ in changed):
        from ..auth import refresh_auth
        refresh_auth(current_app._get_current_object())

    # Both binary paths are read at every spawn rather than at startup, so a change takes
    # effect live - which means the answer to "which ffmpeg is this" has to be re-probed
    # live too, and a missing-tool alert has to be raised or cleared without waiting for a
    # restart. Asked by the shared key list, so a third key cannot reach one of these two
    # hooks and not the other.
    from ..toolchain import TOOLCHAIN_CONFIG_KEYS
    if any(p in TOOLCHAIN_CONFIG_KEYS for p, _, _ in changed):
        from ..toolchain import report_tool_state
        report_tool_state(source='settings')

    # Either of the two numbers can make the read timeout inert, so both are watched - a
    # stall timeout lowered past a perfectly good read timeout is the same misconfiguration
    # as a read timeout raised past the stall timeout, and only one of them is on the ffmpeg
    # card. Re-read rather than reusing `cfg`, which was snapshotted before this save.
    if any(p in ('ffmpeg.read_timeout_seconds', 'watchdog.stall_timeout_seconds')
           for p, _, _ in changed):
        from ..proc_utils import report_read_timeout_state
        report_read_timeout_state(load_config(), source='settings')

    # Changing the global sync interval immediately reschedules all Default accounts
    sync_note = ''
    if path == 'sync.sync_interval_hours' and changed:
        sync_note = _apply_sync_interval_change()

    # The host check job is registered with its interval baked in, so a changed interval
    # re-arms it rather than waiting out the old one (app/account_links.py).
    if path == 'hosts.check_interval_hours':
        from ..scheduler import schedule_host_resolve_check
        schedule_host_resolve_check(current_app._get_current_object())

    # start/end are re-read live by the dispatcher and window_close, so this is purely
    # about keeping hc_window_close's CronTrigger and every window check's displayed
    # next-run in sync with a changed end time - not a prerequisite for the new bounds
    # to take effect.
    if path in ('channel_testing.window.start', 'channel_testing.window.end'):
        from ..scheduler import reschedule_window_jobs
        reschedule_window_jobs()

    # Turning the cache off must actually free the RAM, not just stop it growing - and
    # turning it back on should start from a clean slate rather than an entry built while
    # the setting was off (dev/changelog/597).
    if path == 'search.tag_id_cache_enabled':
        from ..channel_search import clear_tag_channel_ids_cache
        clear_tag_channel_ids_cache()

    # A shorter TTL should take effect immediately, not only once the last-built entry's
    # original (longer) TTL happens to expire on its own.
    if path == 'search.standing_breakdown_cache_ttl_seconds':
        from ..channel_search import clear_standing_breakdown_cache
        clear_standing_breakdown_cache()

    # The logo cache fetch job is registered only while the feature is on, so the toggle
    # has to move the job with it or turning the feature on would do nothing until the
    # next restart (dev/changelog/1056).
    if path == 'recording.logo_cache.enabled':
        from ..scheduler import apply_logo_cache_schedule
        apply_logo_cache_schedule()

    _after_switched_off(path, value)

    if changed:
        _clear_unconfigured_storage_alerts(saved_cfg)

    payload = {'success': True, 'restart_required': needs_restart,
               'changed_from_default': still_changed}
    if sync_note:
        payload['notice'] = sync_note
    gpu = _refresh_gpu_after_save(changed)
    if gpu is not None:
        from ..readiness import READY
        payload['gpu_trial'] = {'ok': gpu.status == READY,
                                'message': _gpu_trial_sentence(gpu)}
    return jsonify(payload)


@settings_bp.route('/api/settings/password', methods=['POST'])
def api_settings_password():
    """Set or change the login-gate password. Body: {current_password?, new_password,
    confirm_password}. current_password is required whenever the gate is actually live -
    never waived just because the caller is already logged in, since the whole-app gate
    has no step-up re-prompt for anything, this included.

    It *is* waived when the gate is inert (auth.enabled false, or no hash), because there
    is then no authentication boundary for it to protect: anyone who can reach this route
    can already rewrite every config value, post_script included. Requiring it there
    protected nothing and broke the documented recovery path - README.md's forgotten-
    password steps leave the old hash in place on purpose, and Settings then refused to
    accept a new password without the one the user had just declared forgotten
    (dev/changelog/487)."""
    from werkzeug.security import check_password_hash, generate_password_hash
    from ..auth import gate_active, password_epoch
    log = logging.getLogger(__name__)
    data = request.get_json(silent=True) or {}
    current_password = data.get('current_password') or ''
    new_password = data.get('new_password') or ''
    confirm_password = data.get('confirm_password') or ''

    if not new_password:
        return jsonify({'error': 'New password is required'}), 400
    if new_password != confirm_password:
        return jsonify({'error': 'New password and confirmation do not match'}), 400

    # One unit under the config write lock, like every load → mutate → save in this file:
    # a concurrent settings save that read before this one writes would otherwise restore
    # the old hash it had snapshotted (dev/docs/BUGS.md 2026-08-15 @ 05:32:07 PM ET).
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        existing_hash = (cfg.get('auth', {}).get('password_hash') or '').strip()
        if existing_hash and gate_active(cfg.get('auth') or {}):
            if not current_password or not check_password_hash(existing_hash, current_password):
                log.warning('Rejected password change: current password did not match')
                return jsonify({'error': 'Current password is incorrect'}), 400

        set_nested(file_cfg, 'auth.password_hash', generate_password_hash(new_password))
        save_config(file_cfg)

    from ..auth import refresh_auth
    refresh_auth(current_app._get_current_object())

    # Every session issued against the old password is now invalid (password_epoch) -
    # including this one. Re-stamp the browser that just did the change so it stays
    # signed in, which is what "signs out every *other* device" means. auth_at is
    # deliberately left alone: the absolute timeout still runs from the original login,
    # so changing a password cannot be used to extend a session indefinitely.
    if session.get('auth_ok'):
        session['auth_pw'] = password_epoch(current_app.config.get('AUTH') or {})

    log.info('Login gate password was %s', 'changed' if existing_hash else 'set')
    return jsonify({'success': True})


@settings_bp.route('/api/settings/ha-api-key', methods=['POST'])
def api_settings_ha_api_key():
    """Generate (or regenerate) the Home Assistant integration's API key. Same show-once/
    hash-only shape as api_settings_password: the plaintext is returned exactly once in
    this response and never stored or logged again - only its hash persists. Unlike a
    password there is nothing for the caller to confirm (it's generated, not typed), and
    no 'current key' check - this single-user app's Settings page is already the trust
    boundary (the same visitor could already rewrite post_script and run code)."""
    from ..auth import new_api_key
    log = logging.getLogger(__name__)

    api_key, key_hash = new_api_key()
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        had_key = bool((cfg.get('integrations', {}).get('home_assistant', {})
                        .get('api_key_hash') or '').strip())
        set_nested(file_cfg, 'integrations.home_assistant.api_key_hash', key_hash)
        save_config(file_cfg)

    log.info('Home Assistant integration API key was %s', 'regenerated' if had_key else 'generated')
    return jsonify({'success': True, 'api_key': api_key})


@settings_bp.route('/api/settings/reveal')
def api_settings_reveal():
    """Return the real stored value of one sensitive config leaf, for the in-field reveal
    (eyeball) control. Gated to _is_sensitive_path leaves - the exact set the read surfaces
    mask - so it can only un-mask what was masked, never read an arbitrary config value.
    (No new secret exposure: this single-user app has no roles, and the login gate - when
    on - already covers this route like every other one; the same visitor can already
    edit every config value, the eyeball just reads back what they can already set.)"""
    path = request.args.get('path', '')
    if not _is_sensitive_path(path):
        return jsonify({'error': 'Not a revealable field'}), 400
    value = load_config()
    for key in path.split('.'):
        if not isinstance(value, dict) or key not in value:
            value = ''
            break
        value = value[key]
    return jsonify({'success': True, 'value': value if isinstance(value, str) else ''})


# Minted once per process (app/version.py). The restart-wait modal holds the value the POST
# below answered with and reloads when a heartbeat reports a different one - proof the
# process was replaced, rather than an inference from catching a failed poll, which a
# container restart faster than one poll interval never produced (dev/changelog/1022).
_INSTANCE_ID = INSTANCE_ID


@settings_bp.route('/api/settings/restart-status')
def api_restart_status():
    return jsonify({'restart_needed': is_restart_needed(), 'instance_id': _INSTANCE_ID, 'held': _restart_held})


# What each blocking status means to a human deciding whether to restart anyway.
# Keyed by RESTART_BLOCKING_STATUSES; a status missing here falls back to the raw value
# rather than being silently dropped from the warning.
_BLOCKING_PHRASE = {
    REC_STATUS_IN_PROGRESS: 'is recording now',
    REC_STATUS_PAUSED: 'is paused mid-recording',
    REC_STATUS_RETRYING: 'is waiting to retry after a stream failure',
    REC_STATUS_CONCATENATING: 'is joining its segments',
    REC_STATUS_ANALYZING: 'is checking the joined file before converting it',
    REC_STATUS_CONVERTING: 'is converting to its final file',
}


def _restart_recordings():
    """Recordings in a blocking status, split ``(working, parked)`` on
    postprocess_waiting_since exactly as tools/check_busy.py splits them: a parked row is
    doing no work and does not block a restart (dev/changelog/952, 1026)."""
    from ..database import Recording, RESTART_BLOCKING_STATUSES
    rows = (Recording.query
            .filter(Recording.status.in_(RESTART_BLOCKING_STATUSES))
            .order_by(Recording.id)
            .all())
    return ([r for r in rows if r.postprocess_waiting_since is None],
            [r for r in rows if r.postprocess_waiting_since is not None])


def _restart_parked_rows(parked=None):
    """Parked recordings as the restart surfaces list them: not blocking, but named with
    what they wait on and what a restart costs them, in the CLI's own words."""
    from ..database import parked_restart_phrase
    if parked is None:
        parked = _restart_recordings()[1]
    return [{
        'id': r.id,
        'name': r.name,
        'status': r.status,
        'label': f'#{r.id} "{r.name}" is ' + parked_restart_phrase(
            r.status, r.postprocess_waiting_on_name, r.conversion_progress_pct),
    } for r in parked]


#: How long people at a TV have to read that ChannelBin is about to restart (dev/changelog/2398).
RESTART_NOTICE_SECONDS = 10
_restart_lock = threading.Lock()
_restart_at = None      # when the restart already asked for happens, on time.monotonic()
_restart_held = []      # what began while the last one waited, and stopped it
_restart_forced = False    # whether any press for the restart now waiting forced it


def _restart_viewer_rows():
    """Everyone a restart would cut off: IPTV output and ChannelBin TV plays, and what is
    playing in a browser tab. A play sent straight to the provider (redirect mode) is not
    here - it does not run through ChannelBin, so a restart leaves it playing. A TV whose app
    plays on by itself afterwards still counts, and its row says so."""
    from .. import output_feed, player_messages, preview
    from ..database import PlayerDevice
    sessions = [s for s in output_feed.live_sessions() if not s.preview]
    on_tvs = {s.device_id for s in sessions if s.device_id is not None}
    back = {i for i, version in PlayerDevice.query.with_entities(PlayerDevice.id, PlayerDevice.app_version)
            .filter(PlayerDevice.id.in_(on_tvs)) if player_messages.comes_back(version)} if on_tvs else set()
    # A browser preview of an output channel is a play of its own; its tab is named below.
    rows = [{
        'id': None, 'kind': 'viewer', 'name': s.channel_name or s.label, 'status': 'WATCHING',
        'label': f'Someone is watching {s.channel_name or s.label}'
                 + (f' on the login "{s.feed_login}"' if s.feed_login else '')
                 + ('; that TV plays it again by itself afterwards' if s.device_id in back else ''),
    } for s in sessions]
    tab = preview.live_session()
    if tab is not None:
        rows.append({'id': None, 'kind': 'viewer', 'name': tab.channel_name, 'status': 'WATCHING',
                     'label': f'"{tab.channel_name}" is playing in a browser tab'})
    return rows


def _restart_starting_rows(minutes):
    """Scheduled recordings that start within `minutes`."""
    from ..database import (Recording, REC_STATUS_SCHEDULED, RESTART_STARTING_GRACE_MINUTES,
                            starting_soon_phrase)
    now = datetime.utcnow()
    return [{
        'id': r.id, 'kind': 'starting', 'name': r.name, 'status': r.status,
        'label': f'#{r.id} "{r.name}" {starting_soon_phrase(r.start_time, now)}',
    } for r in Recording.query.filter(
        Recording.status == REC_STATUS_SCHEDULED,
        Recording.start_time >= now - timedelta(minutes=RESTART_STARTING_GRACE_MINUTES),
        Recording.start_time <= now + timedelta(minutes=minutes),
    ).order_by(Recording.start_time, Recording.id).all()]


def _restart_blocking_rows(busy, starting_minutes=RESTART_STARTING_SOON_MINUTES):
    """Everything a restart would interrupt, as the modal's row list.

    The same set tools/check_busy.py blocks on, so the two restart surfaces - this button
    and the CLI - never disagree about what is in flight, with one exception: who is watching
    is held in this process's memory, which the CLI cannot see, so only this one names it. A parked recording is not in it;
    _restart_parked_rows() reports those. Both read database rows rather than
    app/admission.py's in-memory registry: the CLI runs in a separate process and cannot
    see it, and a surface that saw more than the other would be the harder thing to reason
    about. That registry's docstring is the authority on what it is for.

    Every row here is synthetic except a recording's - 'id' means "recording id" to the
    modal, so anything else sends None rather than an id from another table.
    """
    from ..database import OnDemandTestJob, ChannelTest, Account, EpgSource
    from ..search_index import rebuilding_index_names

    rows = [{
        'id': r.id,
        'kind': 'recording',
        'name': r.name,
        'status': r.status,
        'label': f'#{r.id} "{r.name}" {_BLOCKING_PHRASE.get(r.status, r.status)}',
    } for r in busy]
    rows += _restart_starting_rows(starting_minutes)
    rows += _restart_viewer_rows()

    # A health check run spawns a real ffmpeg probe per channel and can run for hours; the
    # RUNNING row covers the whole run, including the waits between channels where no probe
    # is live. The per-channel tests underneath it carry its job_id, which is what keeps the
    # query below from counting the same run twice.
    rows += [{
        'id': None,
        'kind': 'health-check',
        'name': job.name,
        'status': OD_JOB_STATUS_RUNNING,
        'label': f'Health check "{job.name}" is running',
    } for job in OnDemandTestJob.query.filter_by(status=OD_JOB_STATUS_RUNNING)
                                .order_by(OnDemandTestJob.id).all()]

    # A pre-record check or a "Test now" click - one live probe, and no job row to report
    # it. Only one can exist at a time (the tester is single-run-globally), so touching
    # .channel per row is not an N+1 risk.
    rows += [{
        'id': None,
        'kind': 'channel-test',
        'name': t.channel.name if t.channel else None,
        'status': 'TESTING',
        'label': f'A channel test on "{t.channel.name if t.channel else "a deleted channel"}"'
                 ' is running',
    } for t in ChannelTest.query.filter(ChannelTest.test_ended_at.is_(None),
                                        ChannelTest.job_id.is_(None))
                          .order_by(ChannelTest.id).all()]

    # Restarting mid-rebuild strands it at BUILDING rather than corrupting anything, but
    # still costs the rebuild having to start over and a window of degraded (LIKE-fallback)
    # search until it does.
    rows += [{
        'id': None,
        'kind': 'search-index',
        'name': name,
        'status': 'BUILDING',
        'label': f'Search index "{name}" is rebuilding',
    } for name in rebuilding_index_names()]

    # Blocking since dev/changelog/732 - see tools/check_busy.py::syncing_accounts for why
    # "safely cancellable" stopped being a reason to wave a sync through.
    rows += [{
        'id': None,
        'kind': 'account-sync',
        'name': acc.name,
        'status': ACCOUNT_STATUS_SYNCING,
        'label': f'Account "{acc.name}" is syncing',
    } for acc in Account.query.filter_by(status=ACCOUNT_STATUS_SYNCING).order_by(Account.id).all()]

    # A source refreshing outside its owner's sync (tools/check_busy.py::
    # refreshing_epg_sources for why it blocks). One inside a sync is named by the account.
    rows += [{
        'id': None,
        'kind': 'epg-source',
        'name': src.name,
        'status': 'REFRESHING',
        'label': f'EPG source "{src.name}" is refreshing',
    } for src in EpgSource.query.outerjoin(Account, Account.id == EpgSource.owner_account_id)
                              # A provider's source has no owning account (dev/changelog/1721).
                              .filter(EpgSource.refresh_started_at.isnot(None),
                                      db.or_(Account.id.is_(None),
                                             Account.status != ACCOUNT_STATUS_SYNCING))
                              .order_by(EpgSource.id).all()]

    return rows


@settings_bp.route('/api/settings/restart-parked')
def api_restart_parked():
    """Parked recordings, for the Restart confirm to name before anyone clicks. They never
    make the POST below refuse, so without this a restart with only a parked conversion in
    flight would discard its partial encode with nothing said (dev/changelog/1026). Kept
    off restart-status, which every page polls."""
    return jsonify({'success': True, 'parked': _restart_parked_rows()})


@settings_bp.route('/api/settings/restart-check')
def api_restart_check():
    """What a restart would interrupt right now, without restarting: the POST below's own
    list, plus the version and instance id that say whether an image update took.
    `?minutes=` widens how soon a recording may start, for a caller whose restart takes
    longer than the button's."""
    minutes = request.args.get('minutes', RESTART_STARTING_SOON_MINUTES, type=whole_number)
    if not 0 <= minutes <= 24 * 60:
        return jsonify({'error': 'minutes must be between 0 and 1440'}), 400
    working, parked = _restart_recordings()
    return jsonify({
        'success': True, 'version': __version__, 'instance_id': _INSTANCE_ID,
        'blocking': _restart_blocking_rows(working, minutes),
        'parked': _restart_parked_rows(parked),
    })


@settings_bp.route('/api/settings/restart', methods=['POST'])
def api_restart_now():
    force = bool((request.get_json(silent=True) or {}).get('force'))
    # The blocking-list modal (static/js/maintenance.js::doRestart) renders whatever
    # 'blocking' sends it, so naming a new blocker here is the whole change on the JS side.
    working, parked = _restart_recordings()
    rows = _restart_blocking_rows(working)

    if rows and not force:
        return jsonify({
            'error': 'Work is in flight: ' + '; '.join(r['label'] for r in rows),
            'blocking': rows,
            'parked': _restart_parked_rows(parked),
        }), 409

    starts_in, tvs = _announce_and_restart(force)
    return jsonify({'success': True, 'forced': bool(rows), 'instance_id': _INSTANCE_ID,
                    'starts_in': starts_in, 'tvs_told': tvs})


def _announce_and_restart(force):
    """Tell the TVs that are on, and restart once they have had time to read it: at once with
    none on. (seconds until it happens, how many TVs were told). A second press while one is
    waiting starts no second restart."""
    global _restart_at, _restart_held, _restart_forced
    from .. import player_api, player_messages
    with _restart_lock:
        now = time.monotonic()
        if _restart_at is not None and now < _restart_at:
            # A press that forces it, over one already waiting that did not: the last thing
            # asked for is a restart whatever has begun since, and the timer reads this.
            _restart_forced = _restart_forced or bool(force)
            return math.ceil(_restart_at - now), 0
        _restart_held = []
        _restart_forced = bool(force)
        try:
            told = player_messages.send_restart_notice(player_api.tvs_on_now())
        except SQLAlchemyError as exc:
            # A notice that cannot be written must not stop the restart someone asked for.
            db.session.rollback()
            log.warning('Restarting without telling the TVs first: %s', exc)
            told = []
        if told:
            player_api.messages_changed(told)
            _restart_at = now + RESTART_NOTICE_SECONDS
            timer = threading.Timer(RESTART_NOTICE_SECONDS, _restart_after_notice,
                                    args=(current_app._get_current_object(),))
            timer.daemon = True
            timer.start()
            return RESTART_NOTICE_SECONDS, len(told)
    _restart_now()
    return 0, 0


def _restart_after_notice(app):
    """The TVs have had their seconds. Someone may have begun to watch or record in them, and
    a restart nobody forced is not for them either: it is called off, and the waiting dialog
    says why (`held` in restart-status). Forced by any press while it waited, it restarts."""
    global _restart_at, _restart_held
    with _restart_lock:
        force = _restart_forced
    if not force:
        from .. import player_api, player_messages
        with app.app_context():
            try:
                rows = _restart_blocking_rows(_restart_recordings()[0])
            except Exception as exc:                    # noqa: BLE001 - the restart was asked for
                # Whatever the second look raised, this timer is the only thing that will ever
                # restart: ending here would leave the dialog waiting on a restart that never
                # comes, with no call-off to show.
                db.session.rollback()
                log.warning('Restarting without looking again at what is running: %s', exc)
                rows = []
            if rows:
                try:
                    player_api.messages_changed(player_messages.clear_restart_notices())
                except Exception as exc:                # noqa: BLE001 - still called off
                    # What the look found is still running: a notice that cannot be taken
                    # back expires by itself, and is no reason to restart over it.
                    db.session.rollback()
                    log.warning('The restart notice could not be taken off the TVs: %s', exc)
        if rows:
            with _restart_lock:
                _restart_at, _restart_held = None, [r['label'] for r in rows]
            log.info('The restart was called off: %s', '; '.join(_restart_held))
            return
    _restart_now()


def _restart_now():
    if os.environ.get('CHANNELBIN_DOCKER'):
        # Inside the container, docker/entrypoint.sh execs straight into this process -
        # it IS tini's monitored child, not a detached background service. Shelling out
        # to restart.sh would pkill that child, which makes tini exit and tears down the
        # whole container (the freshly-nohup'd replacement dies with it). Exit this
        # process directly instead and rely on the container's restart policy to bring
        # it back - the same SIGTERM path run.py's handler already uses when restart.sh
        # sends it outside a container.
        _schedule_self_restart()
        return
    # api_restart_now is the enforcement point, so the script is always invoked with --force:
    # its own busy guard would otherwise refuse a restart already approved there, and the
    # refusal would be invisible (Popen output goes to DEVNULL and the exit code is never
    # collected - the UI would report a restart that never happened).
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    subprocess.Popen(
        ['bash', os.path.join(base_dir, 'restart.sh'), '--force'],
        cwd=base_dir,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )


def _schedule_self_restart():
    """Send this process SIGTERM shortly after returning, so the response above has
    time to reach the client first. run.py's own handler kills live captures/conversions
    before the process exits."""
    threading.Timer(0.5, os.kill, args=(os.getpid(), signal.SIGTERM)).start()


@settings_bp.route('/api/settings/restart-notice', methods=['POST', 'DELETE'])
def api_restart_notice():
    """For whatever restarts ChannelBin from outside it, an image update above all: tell the TVs
    that are on (POST), or take it back when the restart is not happening (DELETE). Restarts
    nothing."""
    from .. import player_api, player_messages
    told = (player_messages.send_restart_notice(player_api.tvs_on_now()) if request.method == 'POST'
            else player_messages.clear_restart_notices())
    player_api.messages_changed(told)
    return jsonify({'success': True, 'tvs': len(told)})


# ---------------------------------------------------------------------------
# Backup API
# ---------------------------------------------------------------------------

@settings_bp.route('/api/settings/backups')
def api_backups_list():
    from ..config_backup import list_backups
    return jsonify(list_backups())


@settings_bp.route('/api/settings/backup', methods=['POST'])
def api_backup_now():
    from ..config_backup import do_backup
    try:
        path = do_backup()
        return jsonify({'success': True, 'filename': os.path.basename(path)})
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


@settings_bp.route('/api/settings/diff/<path:filename>')
def api_backup_diff(filename):
    from ..config_backup import get_diff, list_backups
    # Validate the file is actually in the backup dir
    backups = {b['filename']: b['path'] for b in list_backups()}
    if filename not in backups:
        return jsonify({'error': 'Backup not found'}), 404

    try:
        diff_lines = redact_sensitive_diff_lines(get_diff(backups[filename]))
        return jsonify({'diff': diff_lines})
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500


@settings_bp.route('/api/settings/rollback', methods=['POST'])
def api_rollback():
    from ..config_backup import apply_backup, list_backups
    data = request.get_json(silent=True) or {}
    filename = data.get('filename', '')

    backups = {b['filename']: b['path'] for b in list_backups()}
    if filename not in backups:
        return jsonify({'error': 'Backup not found'}), 404

    try:
        changed = apply_backup(backups[filename])
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500
    # A restored config can carry a different recording.logo_cache.enabled, and the job is
    # registered only while the feature is on - so this path has to move the job too, or a
    # rollback that turns logo caching on leaves it doing nothing with nothing saying why
    # (dev/changelog/1056). A switch the backup turns off ends what a save of it would
    # (dev/changelog/2322). The other live-config hooks (auth, toolchain, the search
    # caches) are not fired here: apply_backup() raises the restart banner instead, and the
    # restart applies them all (dev/changelog/1452).
    from ..scheduler import apply_logo_cache_schedule
    apply_logo_cache_schedule()
    for path, _old, new in changed:
        _after_switched_off(path, new)
    _clear_unconfigured_storage_alerts(load_config())
    return jsonify({'success': True})


@settings_bp.route('/api/settings/support-bundle')
def api_support_bundle():
    """Sanitized diagnostic zip, assembled fresh on every request (DESIGN-secrets.md §7)
    - never a copy of dvr.db or raw config.yaml.

    `?names=1` is the user's explicit opt-in to shipping real account and channel names
    instead of pseudonyms (dev/changelog/840). It defaults to off, and the download name
    says which mode produced the file so an opted-in bundle is identifiable after it has
    been saved, mailed or renamed away from the page that produced it."""
    from datetime import datetime
    from ..support_bundle import build_support_bundle
    include_names = request.args.get('names') == '1'
    try:
        data = build_support_bundle(include_names=include_names)
    except Exception as exc:
        return jsonify({'error': f'Support bundle export failed: {exc}'}), 500
    ts = datetime.now(tz=get_display_tz()).strftime('%Y-%m-%d-%H-%M-%S')
    suffix = '-with-names' if include_names else ''
    return send_file(
        BytesIO(data), mimetype='application/zip', as_attachment=True,
        download_name=f'channelbin-support-{ts}{suffix}.zip')


# ---------------------------------------------------------------------------
# Search index maintenance
# ---------------------------------------------------------------------------

# What each index actually backs, in the user's terms - the raw names ('channels',
# 'programs') say nothing about which search box goes slow when one is unusable.
_SEARCH_INDEX_LABELS = {
    'channels': 'Channels (names, categories, EPG IDs)',
    # Not "airings": chan_prog holds each upcoming program once per channel, so a show on
    # three times is one row here and three airings on Search Programs (dev/changelog/1292).
    'programs': 'Programs (upcoming, each once per channel)',
}
#: What one row of each index is, so its count says what it counts rather than "rows".
_SEARCH_INDEX_UNITS = {'channels': 'channels', 'programs': 'programs'}


@settings_bp.route('/api/settings/search-index')
def api_search_index_status():
    """Per-index state for the Settings panel: is search running indexed or degraded, and why.

    The only surface that renders search_index_state at all. Before this the degradation was
    knowable only from an alert firing, which is the 'nothing silent' principle inverted -
    a stale index produces correct-but-slow searches and says nothing (dev/changelog/426).

    `ready` is asked per index through search_index_readiness() rather than inferred from
    `status`, because OK-but-stale is a real and common state that the status column alone
    reports as healthy.
    """
    from ..database import SearchIndexState
    from ..search_index import (SEARCH_INDEX_NAMES, rebuild_in_progress,
                                search_index_readiness)

    rows = {r.name: r for r in
            SearchIndexState.query.filter(SearchIndexState.name.in_(SEARCH_INDEX_NAMES))}
    indexes = []
    for name in SEARCH_INDEX_NAMES:
        state = rows.get(name)
        ready, reason = search_index_readiness(name)
        indexes.append({
            'name': name,
            'label': _SEARCH_INDEX_LABELS.get(name, name),
            'status': state.status if state else 'NEVER_BUILT',
            'row_count': state.row_count if state else None,
            'unit': _SEARCH_INDEX_UNITS.get(name, 'rows'),
            'duration_ms': state.duration_ms if state else None,
            'error': (state.error or None) if state else None,
            # Formatted server-side: the display timezone lives in config and JS must never
            # name a zone of its own (CLAUDE.md Timezones).
            'rebuilt_at': format_local(state.rebuilt_at if state else None,
                                       'short_datetime', none_value=None),
            'ready': ready,
            'reason': reason,
        })
    return jsonify({'success': True, 'indexes': indexes,
                    'rebuilding': rebuild_in_progress()})


@settings_bp.route('/api/settings/search-index/rebuild', methods=['POST'])
def api_search_index_rebuild():
    """Rebuild both search indexes now, off the request thread.

    Until this existed, rebuild_search_indexes() had exactly one caller - the account sync
    close-out - so repairing a FAILED or stranded index meant waiting for a full sync while
    every search took the unindexed scan over 1.9M rows. That scan is what pegged both cores
    for 16 minutes on 2026-08-01.

    Never blocks the request: a programs rebuild measured 76.1s at 411k rows. The worker has
    no request context, so WorkloadRoutedSession routes it to the background connection pool
    and it cannot take a connection UI traffic needs. rebuild_search_indexes() never raises
    and owns its own retry_on_locked commits and alerting, so there is nothing to catch here.
    """
    from ..search_index import manual_rebuild_refusal, rebuild_search_indexes

    refusal = manual_rebuild_refusal()
    if refusal:
        return jsonify({'error': refusal}), 409

    app_obj = current_app._get_current_object()

    def _worker():
        with app_obj.app_context():
            rebuild_search_indexes('manual rebuild')

    threading.Thread(target=_worker, daemon=True, name='search-index-rebuild').start()
    return jsonify({'success': True})


# ---------------------------------------------------------------------------
# The filename template designer (DESIGN.md 15.1/15.4; rollout dev/changelog/441)
#
# The designer is a reusable component rather than a page, so its data comes from
# these three JSON endpoints rather than from a template's context. `/settings/template`
# and templates/template_editor.html were deleted outright in the same change
# (DESIGN.md 11.4: a losing spelling gets deleted, not switched off).
# ---------------------------------------------------------------------------

#: The synthetic program the designer previews against when the user has picked no real
#: airing. Deliberately carries `2160p` in its title: the tag-cleanup rules below it need
#: something to act on, and a sample that demonstrates nothing teaches nothing.
_SAMPLE_PROGRAM_TITLE = 'The Tonight Show 2160p (backup)'


def _sample_sports(program, tz):
    """Sample values for the {sports:...} fields, shown with the built-in sample program only.
    The date and time are the sample program's own, so {sports:date} and {date} agree."""
    from ..tz_utils import to_local
    start = to_local(program['start_time'], tz)
    return {'league': 'NFL', 'event': 'Philadelphia Eagles vs Dallas Cowboys',
            'home': 'Philadelphia Eagles', 'away': 'Dallas Cowboys', 'season': '2026',
            'round': '10', 'venue': 'Lincoln Financial Field', 'city': 'Philadelphia',
            'date': start.strftime('%Y-%m-%d'), 'start_time': start.strftime('%H%M')}


def _sample_program():
    """The built-in sample, with each configured tag's first pattern appended to the title.

    The appended patterns are the point, not noise: without them the two tag-cleanup
    pickers would render a rule list describing substitutions the preview never performs,
    which is the class of quiet mismatch DESIGN.md 15.4 exists to prevent.
    """
    from ..database import Tag
    from datetime import datetime, timedelta
    now = datetime.utcnow().replace(second=0, microsecond=0)
    start = now + timedelta(hours=9, minutes=23)
    title = _SAMPLE_PROGRAM_TITLE
    tag_patterns = [t.patterns[0].pattern for t in Tag.query.order_by(Tag.name).all()
                    if t.patterns]
    if tag_patterns:
        title = title + ' ' + ' '.join(tag_patterns)
    return {
        'title': title,
        'sub_title': '',
        'description': 'Late night talk show with celebrity guests and musical performances.',
        'channel_name': 'NBC',
        'category': 'Talk Show',
        'start_time': start,
        'stop_time': start + timedelta(hours=1),
    }


def _custom_program(args):
    """A program typed into the designer's `Custom` fields. Nothing here is persisted.

    The typed date/start/end are wall-clock values in the display timezone, same as every
    other datetime field in the app - so they are converted to naive UTC here and stored in
    the program dict the same way a real EPGEntry's start_time/stop_time would be. That is
    what lets render_filename_template's own local-timezone conversion produce back exactly
    what was typed, without this function needing to know or care what timezone is
    configured (dev/docs/BUGS.md 2026-08-05).
    """
    from datetime import datetime, timedelta

    def _wall(day, clock, fallback):
        try:
            return datetime.strptime(f'{day} {clock}', '%Y-%m-%d %H:%M')
        except ValueError:
            return fallback

    now_local = to_local(datetime.utcnow()).replace(tzinfo=None, second=0, microsecond=0)
    day = args.get('date', '') or now_local.strftime('%Y-%m-%d')
    start = _wall(day, args.get('start', '') or '00:00', now_local)
    stop = _wall(day, args.get('end', '') or args.get('start', '') or '00:00', start)
    # A show that ends after midnight ends on the NEXT day. Without this an 11:30pm-12:30am
    # program renders {end_time} an hour before {start_time}, which is not a state the user
    # can reach any other way.
    if stop < start:
        stop = stop + timedelta(days=1)
    return {
        'title': args.get('title', ''),
        'sub_title': args.get('sub_title', ''),
        'description': args.get('description', ''),
        'channel_name': args.get('channel', ''),
        'category': args.get('category', ''),
        'start_time': to_naive_utc(start),
        'stop_time': to_naive_utc(stop),
    }


def _preview_program(args):
    """(program dict, subject dict) for the requested source.

    The subject travels back with the preview rather than being assembled on the page,
    because DESIGN.md 15.7 requires the filename and the line describing what it is a
    filename FOR to come from one computation - two of them can disagree about which
    program is being previewed, and the whole screen is then lying.

    An `epg` source whose row is gone falls back to the sample and says so in
    `subject.fell_back`, so a stale picked airing degrades loudly rather than silently
    renaming what the user is looking at.
    """
    src = args.get('src', 'sample')
    fell_back = False
    if src == 'custom':
        program = _custom_program(args)
    elif src == 'epg':
        from ..database import db, EPGEntry
        from ..provider_channels import lead_rows
        entry = db.session.get(EPGEntry, args.get('epg_id', type=whole_number) or 0)
        # The row a listing shows on is its provider channel's lead carrier.
        shown = (lead_rows([entry.provider_channel_id]).get(entry.provider_channel_id)
                 if entry is not None else None)
        if shown is not None:
            program = {
                'title': entry.title or '',
                'sub_title': entry.sub_title or '',
                'description': entry.description or '',
                'channel_name': shown.name,
                'category': entry.category or '',
                'start_time': entry.start_time,
                'stop_time': entry.stop_time,
            }
        else:
            src, fell_back = 'sample', True
            program = _sample_program()
    else:
        src = 'sample'
        program = _sample_program()

    start = program.get('start_time')
    return program, {
        'source': src,
        'fell_back': fell_back,
        'title': program.get('title', ''),
        'channel': program.get('channel_name', ''),
        'start_time': start.strftime('%Y-%m-%dT%H:%M:%S') if start else '',
    }


def _unknown_tokens(template, tag_names):
    """Tokens that will land in the filename literally because nothing substitutes them.

    Resolved server-side because the server owns both halves of the answer - the variable
    registry in app/accounts.py and the Tag rows - and a browser-side copy of either is a
    second source of truth for what is spelled correctly.
    """
    known = {v for v, _ in TEMPLATE_VARIABLES}
    unknown = [t for t in re.findall(r'\{[a-z_]+\}', template) if t not in known]
    unknown += ['{tag:' + m.group(1) + '}' for m in _TAG_TOKEN_RE.finditer(template)
                if m.group(1) not in tag_names]
    sports_fields = {n for n, _ in SPORTS_TEMPLATE_FIELDS}
    unknown += ['{sports:' + m.group(1) + '}' for m in _SPORTS_TOKEN_RE.finditer(template)
                if m.group(1) not in sports_fields]
    # Deduplicated, order preserved: a template repeating one typo should say it once.
    return list(dict.fromkeys(unknown))


@settings_bp.route('/api/filename-designer')
def filename_designer_boot_api():
    """Everything the designer needs to open, in one request.

    One payload rather than template context, because the component opens from more than
    one page (Settings and the Recording Profiles modal, dev/changelog/1161) and a page-supplied
    boot block would have to be duplicated on each of them.
    """
    from ..database import Tag
    cfg = load_config()
    rec = cfg.get('recording', {})
    tags = [{'name': t.name, 'color': t.color,
             'patterns': [p.pattern for p in t.patterns]}
            for t in Tag.query.order_by(Tag.name).all()]
    return jsonify({
        'success': True,
        'template': rec.get('filename_template', config_default('recording.filename_template')),
        'remove': list(rec.get('filename_tags_remove', []) or []),
        'replace': list(rec.get('filename_tags_replace', []) or []),
        'tags': tags,
        'variables': [{'name': v, 'desc': d} for v, d in TEMPLATE_VARIABLES],
        'tag_variables': [{'name': v, 'desc': d} for v, d in tag_template_variables()],
        # The {sports:...} combo's choices (dev/changelog/1498).
        'sports_fields': [{'name': n, 'desc': d} for n, d in SPORTS_TEMPLATE_FIELDS],
        # The designer draws the extension after the filename, so it has to be the one the
        # file will actually carry. Capture always writes .ts; post-processing remuxes it
        # to post_process.format, and with post-processing off the .ts is what survives.
        # Hardcoding .mp4 here would show an extension half of this app's configurations
        # never produce, which is the same defect as the filename itself being wrong.
        'extension': (rec.get('post_process', {}).get('format', 'mp4')
                      if rec.get('post_process', {}).get('enabled', True) else 'ts'),
    })


@settings_bp.route('/api/template-preview')
def template_preview_api():
    """Render a filename template against a sample, a real airing, or typed-in fields.

    Returns BOTH the rendered name and `disk` - the name after app/recorder.py::_safe_name,
    which is the string that actually lands in /dvr. The designer shows only `disk`
    (DESIGN.md 15.4): the old editor previewed the rendered name, which becomes the
    recording's NAME and never its filename, so it promised
    `2026-08-02 - Arsenal v Man City - NBC.mp4` for a file written as
    `2026-08-02_-_Arsenal_v_Man_City_-_NBC.mp4`. dev/docs/BUGS.md 2026-08-03.

    _safe_name stays the only implementation of that rule - the preview is computed here
    rather than in JS precisely so a second spelling of it cannot drift out of step with
    the one the recorder uses.
    """
    template = request.args.get('template', '')
    if not template.strip():
        return jsonify({'error': 'Template cannot be empty.'}), 400

    from ..database import Tag
    program, subject = _preview_program(request.args)
    tag_cleanup = (
        [(n, 'remove') for n in request.args.getlist('remove')] +
        [(n, 'replace') for n in request.args.getlist('replace')]
    )
    tz = get_display_tz()
    # The sample shows sample game values for the {sports:...} fields; a real or typed program
    # shows them empty, which is what a recording no event is matched to gets. Either way the
    # designer says they are filled in from TheSportsDB by the time the file is written.
    sports = _sample_sports(program, tz) if subject['source'] == 'sample' else None

    def _render(t):
        rendered = render_filename_template(t, program, tag_cleanup=tag_cleanup, tz=tz,
                                            sports=sports)
        if sports is None and has_sports_fields(t):
            # What a recording no game is matched to is called, by the same rule.
            return unmatched_sports_name(t, rendered, program.get('title') or '')
        return rendered

    name = _render(template)
    disk = _safe_name(name)
    tag_names = {t.name for t in Tag.query.all()}
    # `also` renders extra templates against the SAME program and the SAME cleanup lists,
    # in the same request. It exists for the `Start from an example` menu, which shows what
    # each example would produce: computing those anywhere else would be a second renderer
    # that can disagree with the live preview about the very thing being compared. Bounded
    # at 8 so a hand-built request cannot turn one preview into an unbounded render loop.
    alsos = [{'template': t, 'disk': _safe_name(_render(t))}
             for t in request.args.getlist('also')[:8] if t.strip()]
    return jsonify({
        'success': True,
        'name': name,
        'disk': disk,
        'also': alsos,
        # The note under the filename appears only when the substitution actually changed
        # something, so a template that survives _safe_name intact carries no sentence
        # explaining a substitution that did not happen (DESIGN.md 15.4).
        'changed': disk != name,
        'unknown': _unknown_tokens(template, tag_names),
        'subject': subject,
        # 'sample', 'empty' or 'title' (an unmatched recording is named by its title) when the
        # template has a {sports:...} field, else None: which sentence the designer shows.
        'sports': (None if not has_sports_fields(template) else 'sample' if sports
                   else 'empty' if _names_a_program(template) else 'title'),
    })


@settings_bp.route('/api/filename-template', methods=['POST'])
def filename_template_save_api():
    """Persist the template and the two tag-cleanup lists.

    Replaces the old form POST to /settings/template. A name in both lists is kept in
    `remove` only - the two modes are mutually exclusive by construction, and the control
    enforces it, but a hand-built request must not be able to store a state the designer
    cannot render.
    """
    data = request.get_json(silent=True) or {}
    template = (data.get('template') or '').strip()
    if not template:
        return jsonify({'error': 'Template cannot be empty.'}), 400
    remove = sorted({str(n) for n in data.get('remove', []) if n})
    replace = sorted({str(n) for n in data.get('replace', []) if n} - set(remove))

    with config_write_lock:
        # The raw FILE dict, not the merged config: writing load_config()'s result back would
        # bake every default into config.yaml as if the user had chosen it.
        cfg = _load_config_file() or {}
        cfg.setdefault('recording', {})
        cfg['recording']['filename_template'] = template
        cfg['recording']['filename_tags_remove'] = remove
        cfg['recording']['filename_tags_replace'] = replace
        save_config(cfg)
        still_changed = 'recording.filename_template' in changed_from_default(load_config())
    return jsonify({'success': True, 'template': template,
                    'remove': remove, 'replace': replace,
                    'changed_from_default': still_changed})


# ---------------------------------------------------------------------------
# Notifications settings
# ---------------------------------------------------------------------------

@settings_bp.route('/settings/notifications', methods=['GET'])
def notifications_settings():
    """The Alerts page's Notifications tab (mockup 106, dev/changelog/2136): the services as rows,
    Delivery as a Settings list, and every kind of alert as a table.

    The services and the kinds are drawn by notifications.js from one boot payload, so a row,
    its count and the Add a service menu come from one computation and a change redraws them
    together (DESIGN.md 15.7). Delivery is server-rendered field rows.
    """
    # Broken-URL detection needs the raw value (a service's URL equal to its own
    # placeholder hint), which the masked payload below can no longer tell apart from a
    # real credential - so compute it before masking, and pass only the resulting boolean
    # through (never the raw url itself).
    raw_cfg = load_config()
    raw_services = raw_cfg.get('notifications', {}).get('services', {})

    # Mask so the service URL inputs render MASK_SENTINEL instead of the real webhook token;
    # the sentinel round-trips back on save via api_notifications_service_save -> save_config.
    cfg = mask_config(raw_cfg)
    notif_cfg = cfg.get('notifications', {})
    services = notif_cfg.get('services', {})
    routing = notif_cfg.get('routing', {})

    # DESIGN.md 15.2: added and enabled are two different things, and `added` needs no
    # new config key - it is "enabled, or a URL is stored", both of which
    # notifications.services.<name> already carries. A service that is configured and
    # then paused therefore keeps its row, and its URL.
    boot_services = {}
    for name, label in SERVICE_LABELS.items():
        scfg = services.get(name, {})
        url = scfg.get('url') or ''
        raw_url = (raw_services.get(name, {}) or {}).get('url') or ''
        boot_services[name] = {
            'label': label,
            'hint': SERVICE_URL_HINTS.get(name, ''),
            'enabled': bool(scfg.get('enabled')),
            'url': url,
            'added': bool(scfg.get('enabled')) or bool(url),
            # A service enabled with its own placeholder hint stored as the URL - see
            # api_notifications_service_save, which rejects this going forward, and
            # notifications.py's create-or-dismiss alert for the same condition.
            'broken': bool(scfg.get('enabled')) and raw_url == SERVICE_URL_HINTS.get(name),
            # None = no override, inherits push_rate_limit_seconds; 0 = unlimited.
            'rate_limit_seconds': scfg.get('rate_limit_seconds'),
        }

    # Merge routing with ALERT_TYPES so every known type appears - except the retired ones,
    # which nothing raises, so a row for them would be a switch that cannot do anything
    # (dev/changelog/928). Their existing rows still render everywhere alerts are shown.
    full_routing = {}
    for key, meta in ALERT_TYPES.items():
        if key in RETIRED_ALERT_TYPES:
            continue
        r = routing.get(key, {})
        full_routing[key] = {
            'label': meta['label'],
            'desc': meta.get('desc', ''),
            'severity': meta['severity'],
            'in_app': r.get('in_app', True),
            'push_services': [s for s in r.get('push_services', []) if s in SERVICE_LABELS],
        }

    from ..database import UserPref
    from .alerts import head_context
    view = db.session.get(UserPref, NOTIFY_VIEW_PREF)
    return render_template(
        'notifications_settings.html', tab='notify', head=head_context(raw_cfg),
        changed_paths={p for p in changed_from_default(raw_cfg)
                       if p in ('flask.public_url', 'notifications.push_rate_limit_seconds')},
        settings_view='advanced' if view and view.value == '"advanced"' else 'basic',
        settings_view_pref=NOTIFY_VIEW_PREF,
        boot={
            'services': boot_services,
            'routing': full_routing,
            'severities': {s: list(SEVERITY_CHIPS[s][:2]) for s in SEVERITY_ORDER},
            'rate_limit': notif_cfg.get('push_rate_limit_seconds', 60),
            'base_url': public_url(cfg),
        },
    )


@settings_bp.route('/api/notifications/services/<name>', methods=['POST'])
def api_notifications_service_save(name):
    if name not in SERVICE_LABELS:
        return jsonify({'error': 'Unknown service'}), 400
    data = request.get_json(silent=True) or {}
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        svc = file_cfg.setdefault('notifications', {}).setdefault('services', {}).setdefault(name, {})
        if 'enabled' in data:
            svc['enabled'] = bool(data['enabled'])
        if 'url' in data:
            new_url = str(data['url']).strip()
            if new_url == SERVICE_URL_HINTS.get(name):
                # dev/docs/BUGS.md 2026-08-11 09:00 PM: that literal string is the field's own
                # example text, never a real credential - saving it silently kills every push
                # to this service. Reject server-side, not just in the JS auto-save handler.
                return jsonify({
                    'error': f"That's the example placeholder for {SERVICE_LABELS[name]}, not "
                             'a real credential - paste the actual Apprise URL instead.'
                }), 400
            svc['url'] = new_url
        if 'rate_limit_seconds' in data:
            raw = data['rate_limit_seconds']
            if raw is None or raw == '':
                svc.pop('rate_limit_seconds', None)
            else:
                try:
                    svc['rate_limit_seconds'] = max(0, int(raw))
                except (TypeError, ValueError):
                    return jsonify({'error': 'Invalid rate limit'}), 400
        save_config(file_cfg)
        # `svc` is the raw file entry, which carries only the leaves the user has actually
        # saved - so read the placeholder condition off the effective service instead, or a
        # leaf still sitting on its default would look absent rather than false/empty.
        effective_svc = {**(cfg.get('notifications', {}).get('services', {}).get(name) or {}),
                         **svc}
    # Outside the lock: this writes to the database, and no path may hold the config lock
    # while taking a DB lock (or the two could be acquired in opposite orders elsewhere).
    if not (bool(effective_svc.get('enabled'))
            and effective_svc.get('url', '') == SERVICE_URL_HINTS.get(name)):
        dismiss_placeholder_url_alert(name)
    # The service has just been reconfigured, so a standing "its sends are failing" claim
    # describes the old settings. It re-raises on the next failed flush if it still holds;
    # leaving it up is what would strand a deliberately-disabled service accused forever,
    # since a disabled service never produces the successful send that clears it.
    dismiss_send_failure_alert(name)
    return jsonify({'success': True})


@settings_bp.route('/api/notifications/services/<name>', methods=['DELETE'])
def api_notifications_service_remove(name):
    """Remove a service: clear its URL, disable it, and drop it from every routing row.

    One save, not three requests. Teardown has to release everything the create path
    acquired (CLAUDE.md defect-class rules) - a removal that left the service selected
    in half the routing rows would silently come back the moment it was re-added, and
    a URL left behind is a credential the page claims it deleted.
    """
    if name not in SERVICE_LABELS:
        return jsonify({'error': 'Unknown service'}), 400
    with config_write_lock:
        file_cfg = _load_config_file() or {}
        notif = file_cfg.setdefault('notifications', {})
        notif.setdefault('services', {})[name] = {'enabled': False, 'url': ''}
        # The raw file's routing rows are the only ones that can name this service: a row
        # still on its default carries an empty push_services list by construction, so
        # there is nothing in the merged-but-unsaved half for this pass to miss. get(),
        # not setdefault() - a file with no routing block of its own must not gain an
        # empty one just because a service was removed.
        for row in (notif.get('routing') or {}).values():
            if isinstance(row, dict) and name in (row.get('push_services') or []):
                row['push_services'] = [s for s in row['push_services'] if s != name]
        save_config(file_cfg)
    dismiss_placeholder_url_alert(name)  # DB write - never under the config lock
    dismiss_send_failure_alert(name)
    return jsonify({'success': True})


@settings_bp.route('/api/notifications/services/<name>/test', methods=['POST'])
def api_notifications_service_test(name):
    if name not in SERVICE_LABELS:
        return jsonify({'error': 'Unknown service'}), 400
    from ..notifications import send_test
    ok, err = send_test(name)
    if not ok:
        return jsonify({'error': err or 'Test notification failed'}), 500
    return jsonify({'success': True})


@settings_bp.route('/api/notifications/routing', methods=['POST'])
def api_notifications_routing_save():
    data = request.get_json(silent=True) or {}
    with config_write_lock:
        cfg, file_cfg = load_for_edit()
        had = cfg.get('notifications', {}).get('routing', {}) or {}
        routing = file_cfg.setdefault('notifications', {}).setdefault('routing', {})
        for alert_type, row in data.items():
            if alert_type not in ALERT_TYPES or not isinstance(row, dict):
                continue
            # A patch, not a replace: the page sends only what was changed on it, so a tab
            # left open never puts back a kind hidden from the Alerts page or the bell since it
            # loaded. routing_row() keeps when and where a hidden kind was hidden
            # (dev/changelog/2135).
            old = had.get(alert_type) or {}
            in_app = bool(row['in_app']) if 'in_app' in row else old.get('in_app', True)
            push = row['push_services'] if 'push_services' in row else old.get('push_services')
            if not isinstance(push, list):
                push = []       # a number or a word, from a request no page of ours sends
            routing[alert_type] = routing_row(
                old, in_app, [s for s in push if isinstance(s, str) and s in SERVICE_LABELS],
                HIDDEN_FROM_NOTIFY)
        save_config(file_cfg)
    return jsonify({'success': True})


@settings_bp.route('/api/notifications/rate-limit', methods=['POST'])
def api_notifications_rate_limit():
    data = request.get_json(silent=True) or {}
    try:
        seconds = max(1, int(data.get('seconds', 60)))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid value'}), 400
    with config_write_lock:
        file_cfg = _load_config_file() or {}
        file_cfg.setdefault('notifications', {})['push_rate_limit_seconds'] = seconds
        save_config(file_cfg)
        still_changed = 'notifications.push_rate_limit_seconds' in changed_from_default(load_config())
    return jsonify({'success': True, 'changed_from_default': still_changed})
