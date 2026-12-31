import json
import logging
import logging.handlers
import os
import threading
import time

from flask import (Flask, current_app, flash, has_app_context, jsonify, redirect, request,
                   url_for)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError
from werkzeug.exceptions import RequestEntityTooLarge

from .db_utils import BACKGROUND_BIND, WorkloadRoutedSession
from .fs_utils import PATH_MISSING, PATH_OK, describe_dir_problem, probe_dir

# session_options['class_'] is Flask-SQLAlchemy's documented seam for customizing db.session.
# WorkloadRoutedSession is what sends work with no request behind it to the background
# connection pool, so UI traffic cannot take the connection a sync or a recording needs -
# see its docstring for the rule and dev/changelog/423 for the incident behind it.
db = SQLAlchemy(session_options={'class_': WorkloadRoutedSession})
csrf = CSRFProtect()


def create_app(config_overrides=None, start_scheduler=True):
    """Build the Flask app.

    config_overrides: nested dict deep-merged on top of config.yaml (the test seam -
        temp DB path, redirected output dirs). None → production behavior unchanged.
    start_scheduler: when False, skips the live APScheduler/jobstore/resume machinery
        so tests get a plain request-serving app. None of the prod call sites pass
        either arg, so create_app() stays byte-identical in production.
    """
    app = Flask(__name__, template_folder='../templates', static_folder='../static')
    # '/accounts/' serves the same page as '/accounts' instead of 404ing. A Rule copies
    # this setting when it is added, so it must be set before any blueprint registers.
    app.url_map.strict_slashes = False
    # Before any blueprint registers a rule: an `<int:...>` past 64 bits is no route (404),
    # never a number bound into SQLite (dev/changelog/2270).
    from .url_numbers import IntegerConverter
    app.url_map.converters['int'] = IntegerConverter

    from .config import load_config, migrate_config
    from .version import __version__
    cfg = load_config(overrides=config_overrides)

    _setup_logging(cfg)
    logging.getLogger(__name__).info('ChannelBin %s starting', __version__)

    # Bring config.yaml forward across key renames/moves, then re-read it so the rest
    # of startup sees the migrated values. Logging is deliberately configured BEFORE this
    # rather than after: a migration rewrites the user's config.yaml and says what it did,
    # and those lines have to land somewhere.
    pre_migration_log_file = cfg['logging'].get('file')
    migrate_config(config_overrides)
    cfg = load_config(overrides=config_overrides)

    # The one exception to "logging keys are never migrated" (config migration 5 moves
    # logging.file on a container that had none). Without this the migration would write the
    # setting and the boot that performed it would still log nowhere but stdout, so the Logs
    # page stays empty until a second restart - the same symptom the migration exists to fix,
    # just delayed past the point where anyone would connect the two (dev/changelog/981).
    # Guarded on the value actually moving, so the ordinary startup re-configures nothing.
    if cfg['logging'].get('file') != pre_migration_log_file:
        _setup_logging(cfg, force=True)
        logging.getLogger(__name__).info(
            'Logging reconfigured by a config migration - now writing %s',
            cfg['logging'].get('file') or 'stdout only')

    app.secret_key = _resolve_secret_key(cfg)
    db_uri = 'sqlite:///' + cfg['database']['path']
    app.config['SQLALCHEMY_DATABASE_URI'] = db_uri
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    # Stored on the app rather than re-read later: init_scheduler() builds its own engine
    # and must configure it from the app it was handed, never a fresh load_config() - that
    # is how a test app's jobstore came to write into the live dvr.db (BUGS.md 2026-07-18).
    from .db_utils import DEFAULT_CACHE_SIZE_MB, DEFAULT_WAL_SIZE_LIMIT_MB
    app.config['SQLITE_CACHE_SIZE_MB'] = cfg['database'].get(
        'cache_size_mb', DEFAULT_CACHE_SIZE_MB)
    app.config['SQLITE_WAL_SIZE_LIMIT_MB'] = cfg['database'].get(
        'wal_size_limit_mb', DEFAULT_WAL_SIZE_LIMIT_MB)

    # Same reasoning as the two above: init_scheduler() reads this from app.config, never a
    # fresh load_config(), so config_overrides reaches it and a test app gets its own private
    # pidfile instead of racing every other test process against the real repo's instance/
    # (dev/docs/BUGS.md 2026-08-14 - the singleton guard this claims for).
    from .config import resolve_app_path, DEFAULT_PIDFILE_PATH
    app.config['PIDFILE_PATH'] = resolve_app_path(
        cfg['flask'].get('pidfile_path') or DEFAULT_PIDFILE_PATH)

    # Same reasoning as the two above, and the same hazard: _launch_segment runs in a
    # background thread, so resolving this from a runtime load_config() would read the real
    # config.yaml and spool a test's capture stderr into the production directory. Resolved
    # here, where config_overrides are honored, so make_test_app can sandbox it.
    capture_log_dir = resolve_app_path(cfg['recording'].get('capture_log_dir', 'capture-logs'))
    app.config['CAPTURE_LOG_DIR'] = capture_log_dir
    from .player_app import dir_for as player_app_dir
    app.config['PLAYER_APP_DIR'] = player_app_dir(cfg)
    # Creating the directory is every app build's business - CAPTURE_LOG_DIR has to be
    # usable the moment one spawns a capture. Sweeping the spools inside it is NOT: that
    # moved to init_scheduler(), behind the pidfile claim, in dev/changelog/967. Sweeping
    # here deleted a live recording's spool whenever a second app was built against the
    # real config while the service was up, and the segment lost its diagnostics silently.
    try:
        os.makedirs(capture_log_dir, exist_ok=True)
    except OSError as exc:
        # Not fatal: capture must still run without its diagnostics (Product Principle 2 -
        # a diagnostic never harms the capture). _launch_segment degrades to DEVNULL.
        logging.getLogger(__name__).warning(
            'Could not create capture log dir %s: %s - segment stderr will not be captured',
            capture_log_dir, exc)

    # Same pattern as SQLITE_CACHE_SIZE_MB / CAPTURE_LOG_DIR above: resolved from the
    # already-loaded `cfg` (which honors config_overrides), never via a fresh
    # app.auth.refresh_auth() call here - that re-reads config.yaml with no overrides, so
    # calling it at create_app() would silently replace a test's extra_overrides={'auth':
    # ...} with whatever's on disk. refresh_auth() is for the *runtime* re-read the
    # settings write paths need after a password/settings change.
    from datetime import timedelta
    auth_cfg = dict(cfg.get('auth') or {})
    app.config['AUTH'] = auth_cfg
    timeout_minutes = auth_cfg.get('session_timeout_minutes') or 0
    # 0 = stay logged in indefinitely on that device, which still needs a real cookie
    # expiry to survive a browser restart - a year is effectively "forever" here.
    app.config['PERMANENT_SESSION_LIFETIME'] = (
        timedelta(minutes=timeout_minutes) if timeout_minutes > 0 else timedelta(days=365))

    # Two pools on one database file. Both sizes are chosen, not inherited: before
    # dev/changelog/423 there was no pool setting anywhere in the tree, so SQLAlchemy's 5 + 10
    # default applied by accident and UI traffic and background work competed for the same 15
    # connections - which is how a burst of search scans came to kill an account sync. Every
    # number, and the memory arithmetic that bounds them, is reasoned out in app/config.py's
    # `database` defaults; changing them there is the supported way, and takes effect on
    # restart because engines are built once, here.
    #
    # MUST be set before db.init_app(app) below - init_app builds the engines and, in its own
    # words, "changes to application config after this call will not be reflected".
    db_cfg = cfg['database']
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_size': db_cfg['pool_size'],
        'max_overflow': db_cfg['max_overflow'],
        'pool_timeout': db_cfg['pool_timeout'],
    }
    app.config['SQLALCHEMY_BINDS'] = {
        BACKGROUND_BIND: {
            'url': db_uri,
            'pool_size': db_cfg['background_pool_size'],
            'max_overflow': db_cfg['background_max_overflow'],
            'pool_timeout': db_cfg['background_pool_timeout'],
        },
    }

    # Installed BEFORE csrf.init_app() below, deliberately: before_request functions run in
    # registration order, and an unauthenticated POST with no session has no CSRF token
    # either, so if CSRF ran first it would answer with "CSRF token missing" - true, but
    # not the real reason, and not what util.js's 401+X-Auth-Required handling looks for
    # (CLAUDE.md 'failure paths must be observable': name the actual reason). Registering
    # here means the auth gate always gets first refusal, so a session-less request is
    # denied for being logged out, not for lacking a token it was never going to have. Safe
    # to install before register_blueprints() has even returned control here - the gate
    # closure reads request.endpoint at REQUEST time, by which point url_map is always
    # fully built (register_blueprints() already ran above), not at registration time.
    from .auth import install as install_auth_gate
    install_auth_gate(app)

    # CSRF: app-wide token check on every POST/PUT/DELETE/PATCH (Flask-WTF).
    # No token expiry - guide/dashboard tabs legitimately sit open for days, and the
    # default 3600s limit would start rejecting their fetches mid-recording.
    app.config['WTF_CSRF_TIME_LIMIT'] = None
    # SSL_STRICT compares Referer against request.host over HTTPS - exactly the check
    # that breaks behind Host-rewriting reverse proxies (dev/changelog/138). The token
    # itself is the protection; keep this off.
    app.config['WTF_CSRF_SSL_STRICT'] = False
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    # Most installs serve plain HTTP on the LAN, where a Secure cookie would never be
    # sent - killing the session, and CSRF validation with it. auth.cookie_secure is the
    # opt-in for an always-HTTPS deployment; it's a RESTART_REQUIRED_KEYS entry because
    # this is read once here, at app build time.
    app.config['SESSION_COOKIE_SECURE'] = bool(auth_cfg.get('cookie_secure'))

    # The one route with a request cap of its own. Set here because CSRFProtect, next, is what
    # reads the body; after the login gate, so a caller it refuses keeps the small cap.
    from .player_app import MAX_REQUEST_BYTES as PLAYER_APP_MAX_REQUEST_BYTES

    @app.before_request
    def _larger_upload_cap():
        if request.endpoint == 'iptv_output.upload_tv_app':
            request.max_content_length = PLAYER_APP_MAX_REQUEST_BYTES

    csrf.init_app(app)
    # The first of two CSRF exemptions (CLAUDE.md, CSRF). The MCP route never reads the session cookie -
    # its only credential is a bearer key in a header, which another site's page cannot attach
    # without a CORS preflight the route never grants - so a token check there guards nothing
    # and would refuse every AI app (app/routes/ai_mcp.py, dev/changelog/1811).
    from .routes.ai_mcp import mcp_bp
    csrf.exempt(mcp_bp)
    # The second: the player API, for the same reason. A TV's only credential is its device
    # token in a header, and no route of it reads the session cookie (app/routes/player_api.py,
    # dev/changelog/2292).
    from .routes.player_api import gate as player_api_gate, player_api_bp
    csrf.exempt(player_api_bp)
    # Its token gate runs here, ahead of the JSON body check below, so a request with no
    # token is refused for that whatever its body holds.
    app.before_request(player_api_gate)

    from .json_numbers import number_problem

    # Every route reads its JSON body as an object (`request.get_json(silent=True) or {}`), so
    # an array, string or number there would raise in the view and answer 500, and so would a
    # number too large for `int()` or SQLite (app/json_numbers.py). Refused here,
    # once, after the auth gate and the CSRF check have had their say. It runs BEFORE a
    # blueprint's own before_request (the key gates of routes/ha.py and routes/output_feed.py,
    # both GET-only): a blueprint that gains a JSON write route behind its own gate must
    # check its key first, as the player API's does above. The MCP route is left alone: JSON-RPC's own handler answers for a
    # body of any shape.
    @app.before_request
    def _refuse_non_object_json():
        if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE') or request.blueprint == mcp_bp.name:
            return None
        try:
            if request.is_json:
                body = request.get_json(silent=True)
                if body is not None and not isinstance(body, dict):
                    return jsonify({'error': 'The request body must be a JSON object.'}), 400
            elif request.mimetype in ('', 'text/plain'):
                # Some views read their body with force=True, so a body sent as plain text
                # reaches them as JSON. Only the raw bytes are kept (so those views still read
                # them) and the parse is not cached, so a view that does not force never sees
                # one. A form or an upload is never read here.
                try:
                    body = json.loads(request.get_data())
                except ValueError:
                    body = None
            else:
                return None
        except RecursionError:
            # `silent` does not cover it: a body nested a thousand deep.
            return jsonify({'error': 'The request body is nested too deeply.'}), 400
        problem = number_problem(body)
        if problem:
            return jsonify({'error': problem}), 400
        return None

    from .auth import wants_json as _wants_json
    from .profile_posters import MAX_REQUEST_BYTES

    # App-wide rather than per view, because CSRFProtect parses the form body in a
    # before_request hook - a cap set inside a view would arrive after the bytes were
    # already read. The uploads this app takes are a profile's poster or background image
    # (app/profile_posters.py), which this cap fits, and the ChannelBin TV app, which has a larger
    # one of its own (_larger_upload_cap above); every other request body is a small form or JSON
    # document.
    app.config['MAX_CONTENT_LENGTH'] = MAX_REQUEST_BYTES

    @app.errorhandler(CSRFError)
    def _handle_csrf_error(e):
        if _wants_json(request):
            return jsonify({'error': 'CSRF token missing or invalid - reload the page'}), 400
        flash('Security check failed (CSRF token missing or invalid) - please retry.', 'error')
        return redirect(request.referrer or url_for('dashboard.dashboard'))

    @app.errorhandler(RequestEntityTooLarge)
    def _handle_too_large(e):
        message = (f'That upload is larger than the {(request.max_content_length or MAX_REQUEST_BYTES) // (1024 * 1024)} MB '
                   f'this app accepts.')
        if request.blueprint == player_api_bp.name:
            # Its cap is in bytes, not megabytes (player_api.MAX_BODY_BYTES), and its reader a TV.
            return jsonify({'error': 'That request is larger than the player API takes.'}), 413
        if _wants_json(request):
            return jsonify({'error': message}), 413
        flash(message, 'error')
        return redirect(request.referrer or url_for('dashboard.dashboard'))

    # Always wrapped: whether a request's forwarded headers are believed is decided per
    # request, by its port and its peer. The policy is what this process is doing, as against
    # what config.yaml says now: read here once, so a page asking "is a proxy believed" asks it.
    from . import proxy_trust
    app.config[proxy_trust.CONFIG_KEY] = proxy_trust.policy_from(cfg)
    app.wsgi_app = proxy_trust.ProxyTrust(app.wsgi_app, app)

    db.init_app(app)

    with app.app_context():
        from . import database  # noqa: F401 - registers models
        from .migrations import is_fresh_db, run_migrations
        # Before the first query of startup, not after it: this arms the pragma listener on
        # every engine without opening a connection, so no connection can be born with
        # SQLite's fail-fast busy_timeout=0 and keep it for its pooled life. _configure_sqlite
        # below still applies them directly, for a connection that got in ahead of this.
        _register_sqlite_pragmas(app.config['SQLITE_CACHE_SIZE_MB'],
                                 app.config['SQLITE_WAL_SIZE_LIMIT_MB'])
        _rename_legacy_account_tables()
        fresh = is_fresh_db()  # must be checked before create_all builds the schema
        tags_table_is_new = not _table_exists('tags')
        db.create_all()
        # Steps run ORM code against a channels table that may not have the duplicate
        # fold's columns yet; migration 88 owes the full recompute, discharged below.
        from . import duplicate_streams
        with duplicate_streams.suspended():
            run_migrations(fresh_db=fresh, cfg=cfg)
        # Unconditional, and it has to be: the FTS5 search indexes are raw virtual tables
        # with no ORM model, so create_all() can't build them, and run_migrations() skips
        # every step on a fresh DB. Without this a brand-new database - and the test
        # suite's schema template - would have no search index tables at all.
        from .search_index import ensure_search_index_schema, reconcile_interrupted_builds
        ensure_search_index_schema()
        # A BUILDING row belongs to a process that died mid-rebuild; nothing else ever
        # clears it, and until something does, every search takes the unindexed scan. Here
        # rather than later: no scheduler job and no request can have started a rebuild yet,
        # so anything found BUILDING is provably stranded (dev/changelog/425).
        reconcile_interrupted_builds()
        # The same shape for the EPG similarity scan: a RUNNING row here is a process that
        # died mid-scan, and a page would otherwise show it running forever.
        from .epg_similarity import reconcile_interrupted_scans
        reconcile_interrupted_scans()
        # A repair a migration step cannot perform itself: undoing a double-counted health
        # observation is a full replay of the channel's ledger, which is ORM code and only
        # exists here. The step registered the obligation; this discharges it, and does
        # nothing at all on every startup after that (dev/changelog/951).
        from .health_recompute import repair_duplicated_capture_corrections
        repair_duplicated_capture_corrections(cfg)
        # Migration 83's obligation, for the same reason: it needs the global cleanup lists
        # from the cfg held here (dev/changelog/1161).
        from .accounts import backfill_profile_filename_cleanup
        backfill_profile_filename_cleanup(cfg)
        # Migration 88's: the fold's ranking reads sync.channel_missing_after_days from the
        # cfg held here (dev/changelog/1172).
        duplicate_streams.backfill_fold(cfg)
        # Migration 176's: a provider channel is written by the fold's recompute, which
        # reads the same cfg (dev/changelog/2029).
        from . import provider_channels
        provider_channels.backfill(cfg)
        # Migration 179's: the IPTV output's switch, items, login lists, dynamic members and
        # picture sources move from an account's row to its provider channel
        # (dev/changelog/2036). BEFORE the answers' backfill below: it reads which row was a
        # guide row and that row's own switch, and migration 182's half of that backfill
        # gives every row of a guide stream the flag (dev/changelog/2043).
        from . import output_feed
        output_feed.backfill_provider_channels()
        # Migration 181's and 182's: a provider channel takes the answers its rows hold
        # (its own guide row among them) and its stream's score, before anything else
        # reads or moves them (dev/changelog/2042, dev/changelog/2043).
        from . import channel_answers
        channel_answers.backfill(cfg)
        # Migration 177's: a member's provider channel exists only after the backfill above,
        # and members that are one stream are folded with a group event each
        # (dev/changelog/2032).
        from . import channel_groups
        channel_groups.backfill_member_channels()
        # Migration 178's: a recording's and a rule pick's provider channel, read from the
        # row each names (dev/changelog/2033).
        from . import recording_copies
        recording_copies.backfill_targets(cfg)
        # Migration 183's: a sports match and a recording's source listing take the provider
        # channel of the row each named, and one stream's copies of a match fold into one
        # (dev/changelog/2044).
        from . import sports_match
        sports_match.backfill_provider_channels()
        # Migration 180's: each stream's copies of the guide fold into the one its provider
        # channel keeps, by the resolver an import uses (dev/changelog/2039).
        from . import epg_sources
        epg_sources.backfill_provider_guides(cfg)
        # Migration 98's: a default hide rule hides nothing until the one writer of
        # Channel.hidden runs, which is ORM code (dev/changelog/1276).
        from . import channel_hiding
        channel_hiding.apply_default_rules()
        # Migration 143's: the per-account rule counts are refresh_rule_stats(), ORM code
        # (dev/changelog/1678).
        channel_hiding.backfill_rule_account_counts()
        # Migration 229's: which lines of a lineup are headings is ORM code (dev/changelog/2471).
        channel_hiding.apply_lineup_heading_rule()
        # Migration 187's: which accounts are really curated lists, asked once. Each becomes a
        # lineup in the background (app/lineup_conversion.py), never during the upgrade.
        from . import lineup_conversion
        lineup_conversion.find_at_upgrade()
        # Migration 211's (and 194's): the checks on record of an event or team channel outside
        # its game's time stop counting, and the scores that read them are replayed
        # (dev/changelog/2372).
        from . import event_channels
        # The categories a person or a guide answered for, before anything asks which are event ones.
        from . import event_categories
        event_categories.reload()
        event_channels.backfill_outside_game(cfg)
        # Migration 212's: the switch for using those channels is off on a new install and stays
        # on for one that had none (dev/changelog/2372).
        event_channels.keep_on_at_upgrade()
        # Migration 159's: today's order is the output's catalog, ORM code; then anything the
        # last process added without recording it gets its place (dev/changelog/1797).
        from . import output_arrangement
        output_arrangement.backfill(cfg)
        output_arrangement.reconcile_guarded('startup')
        duplicate_streams.install_listener()
        recording_copies.install_listener()
        # Score replays the fold queued and a run that stopped never did
        # (HealthRescorePending, dev/changelog/1883). After the fold's own backfill above.
        from .health_recompute import settle_stream_changes
        settle_stream_changes(cfg, resumed=True)
        # A guide re-resolve a merge of provider channels left owed (dev/changelog/2039).
        epg_sources.settle_owed_guides(epg_sources.case_sensitive_matching(cfg), resumed=True)
        _ensure_system_health_job()
        _retire_sports_file_names()
        _move_main_output_login()
        from . import output_feed
        output_feed.recover_shutdown_plays(app)
        output_feed.sweep_rewind(cfg)
        from .commercials import live as commercials_live
        commercials_live.settle_at_start()
        commercials_live.refresh(cfg)
        from . import player_messages
        player_messages.clear_restart_notices()
        if tags_table_is_new:
            _seed_default_tags()
        if fresh:
            _seed_default_hide_rules()
        _ensure_dvr_dir(cfg)
        _ensure_image_dirs(cfg)
        _configure_sqlite(app.config['SQLITE_CACHE_SIZE_MB'],
                          app.config['SQLITE_WAL_SIZE_LIMIT_MB'])
        _warn_when_pools_are_exhausted(db_cfg)
        _check_config_file_missing(cfg, fresh)
        # Not refresh_auth() - that re-reads config.yaml and would discard config_overrides,
        # per the comment above where auth_cfg was resolved. Both paths hand the same dict
        # to the same reporter instead, so a hand-edited enabled-but-hashless auth block is
        # loud at startup and not only after the next settings save.
        from .auth import report_gate_state
        report_gate_state(auth_cfg, source='startup')
        # Which ffmpeg/ffprobe this install actually resolved, said out loud once per
        # process. Deliberately NOT a startup refusal when one is missing
        # (dev/changelog/910): the app still boots, and the warning goes to the UI rather
        # than to a log nobody is reading. Two subprocess spawns, cached process-wide for
        # the life of the process, so this is paid once and never per request.
        from .toolchain import report_tool_state
        report_tool_state(source='startup',
                          configured_ffmpeg_path=cfg['ffmpeg'].get('path', 'ffmpeg'),
                          configured_ffprobe_path=cfg['ffmpeg'].get('ffprobe_path', ''))
        # Handed the same resolved cfg for the same reason report_gate_state is: a
        # hand-edited config.yaml must be as loud at startup as a settings save is.
        from .proc_utils import report_read_timeout_state
        report_read_timeout_state(cfg, source='startup')

    from .routes import register_blueprints
    register_blueprints(app)

    # Dev-only: expose dev/mockups/ at /mockups/ when explicitly enabled. Gated here
    # (not in register_blueprints) so a deploy with the flag off never has the route.
    if cfg['flask'].get('serve_mockups'):
        from .routes.mockups import mockups_bp
        app.register_blueprint(mockups_bp)
        logging.getLogger(__name__).info('Dev mockups route enabled at /mockups/')

    from .config import is_restart_needed, default_display
    from .tz_utils import get_display_tz_name, get_time_format
    from . import health_bands as _health_bands

    # Health-band filters. Pure functions of (score, bands) - the bands come from the
    # `health_bands` context global below, which is resolved once per request, so a filter
    # used inside a `{% for %}` reads no config and touches no disk (CLAUDE.md "No hidden
    # I/O in per-row loops"). dev/changelog/771.
    @app.template_filter('health_css')
    def _health_css(score, bands):
        """The `.hb-*` CSS modifier for a score. None (never tested) gets `hb-none`."""
        if score is None:
            return 'hb-none'
        return f'hb-{_health_bands.band_for(score, bands)}'

    @app.template_filter('health_band_label')
    def _health_band_label(score, bands):
        """The band's label with its configured range, e.g. "Fair (50-79)"."""
        if score is None:
            return _health_bands.UNTESTED_LABEL
        band = _health_bands.band_by_key(bands, _health_bands.band_for(score, bands))
        return band.label if band is not None else ''

    # Pure: a dict lookup on a module constant, so it is safe inside a `{% for %}`.
    from .database import event_label as _event_label
    app.template_filter('event_label')(_event_label)

    # A global rather than a context value so the imported field macros see it without
    # `with context`. Pure: reads the _DEFAULTS constant only (dev/changelog/1003).
    app.jinja_env.globals['default_display'] = default_display
    # The one sentence every page that names the TV Guide's own check explains it with.
    from .channel_groups import SYSTEM_CHECK_SENTENCE
    app.jinja_env.globals['system_check_sentence'] = SYSTEM_CHECK_SENTENCE

    # The recording-status vocabulary, for the browser's half of it (static/js/util.js's
    # recStatusLabel()). A global rather than a context value because it is a module
    # constant - no request state reaches it and no I/O builds it (dev/changelog/1083).
    from .fmt_utils import REC_STATUS_BADGES, REC_STATUS_LABELS, REC_WAITING_LABEL
    app.jinja_env.globals['rec_status_vocab'] = {
        'labels': REC_STATUS_LABELS, 'badges': REC_STATUS_BADGES, 'waiting': REC_WAITING_LABEL,
    }
    # The statuses a sync stops on, so the account page marks exactly those red.
    from .accounts import PROVIDER_INACTIVE_STATUSES
    app.jinja_env.globals['provider_inactive_statuses'] = PROVIDER_INACTIVE_STATUSES
    # The account and sync-log status vocabularies (app/database.py), so a template
    # compares `status == ACCOUNT_STATUS.OK` against the one declared spelling rather than
    # re-typing it - the shape of the incident where a re-typed literal matched nothing
    # forever (CLAUDE.md, "one flag, one meaning"). Constants: no request state, no I/O.
    from types import SimpleNamespace
    from .database import status_vocabularies
    vocab = status_vocabularies()
    for family, members in vocab.items():
        app.jinja_env.globals[family] = SimpleNamespace(**members)
    # The same vocabularies for the browser: base.html serves them in a meta tag that
    # util.js::statusVocab() reads, the way the health bands and the recording-status
    # labels already travel, so a script keys on `statusVocab('ACCOUNT_STATUS').SYNCING`
    # and never on a spelling of its own.
    app.jinja_env.globals['status_vocab'] = vocab
    # The statuses a recording never leaves, for a page's own script to stop its refresh
    # on without typing the list again (dev/changelog/2269).
    from .database import REC_ENDED_STATUSES
    app.jinja_env.globals['REC_ENDED_STATUSES'] = REC_ENDED_STATUSES
    # account_links.next_stream()'s states and unusable_reasons()' answers, for the account
    # and channel pages to compare against the declared spellings (dev/changelog/1671).
    from . import account_links as _links
    app.jinja_env.globals['NEXT_STREAM'] = SimpleNamespace(
        FREE=_links.NEXT_FREE, FULL=_links.NEXT_FULL, BLOCKED=_links.NEXT_BLOCKED,
        UNUSABLE=_links.NEXT_UNUSABLE)
    app.jinja_env.globals['UNUSABLE'] = SimpleNamespace(
        HOSTS=_links.UNUSABLE_HOSTS, LOGINS=_links.UNUSABLE_LOGINS,
        LOGIN_HOSTS=_links.UNUSABLE_LOGIN_HOSTS)
    # A lineup's states and an entry's, for the lineup screens to compare against the
    # declared spellings (dev/changelog/2051).
    from . import provider_lineups as _pl, provider_lineups_view as _plv
    app.jinja_env.globals['LINEUP_STATE'] = SimpleNamespace(**_plv.STATES)
    app.jinja_env.globals['LINEUP_ENTRY'] = SimpleNamespace(**_pl.ENTRY_STATES)
    # The one way a template draws an icon (app/icons.py). Pure: a dict lookup and
    # url_for, so it is safe inside a `{% for %}`.
    from .icons import ICONS as _ICONS, SPRITE as _ICON_SPRITE, make_jinja_icon
    app.jinja_env.globals['icon'] = make_jinja_icon(url_for)
    app.jinja_env.globals['icon_sprite'] = _ICON_SPRITE
    app.jinja_env.globals['icon_names'] = ' '.join(_ICONS)
    # The sidebar, the More sheet, the tab bar and the trail, from one definition
    # (app/nav.py). Pure functions of their arguments, so safe in a template loop.
    from . import nav as _nav
    app.jinja_env.globals['NAV'] = SimpleNamespace(
        groups=_nav.GROUPS, get_started=_nav.GET_STARTED, home=_nav.HOME,
        tabbar=_nav.tabbar, tab_boot=_nav.tab_boot, slot_names=_nav.slot_names, trail=_nav.trail,
        WHEN_SETUP_LEFT=_nav.WHEN_SETUP_LEFT, WHEN_REPLACEMENTS=_nav.WHEN_REPLACEMENTS)

    from . import seat_moves as _seat_moves

    # How long the server took to build a page, on the page's own response, where a
    # browser's network tools show it (Server-Timing) and dev/tools/page_timing_check.py
    # reads it: `total` is the wait, `cpu` the part this request's own thread worked. The
    # two apart mean the request waited on something else (another thread, the disk).
    # Stamped by the signal that fires before every before_request gate.
    from flask import request_started as _request_started

    def _stamp_request_start(sender, **_extra):
        request.environ['channelbin.request_clock'] = (time.perf_counter(), time.thread_time())
    _request_started.connect(_stamp_request_start, app, weak=False)

    @app.after_request
    def _server_timing(response):
        started = request.environ.get('channelbin.request_clock')
        if started is not None and response.mimetype == 'text/html':
            total = (time.perf_counter() - started[0]) * 1000
            cpu = (time.thread_time() - started[1]) * 1000
            response.headers['Server-Timing'] = f'total;dur={total:.1f}, cpu;dur={cpu:.1f}'
        return response

    @app.after_request
    def _settle_health_rescores(response):
        from .health_recompute import settle_owed_after_request
        settle_owed_after_request(app.logger)
        return response

    @app.context_processor
    def inject_globals():
        cfg = load_config()
        nav_poll_seconds = cfg['display'].get('nav_poll_interval_seconds', 15)
        bands = _health_bands.resolve_bands(cfg)
        # Sidebar counts (cheap COUNT queries; live/alert counts are refreshed
        # client-side by the /api/nav-status poll after initial render)
        from .database import Recording, UserPref
        nav_recordings_total = db.session.query(db.func.count(Recording.id)).scalar() or 0
        # The Get started link's "N left": the cached count, and only while the facts it was
        # read from are unchanged. Never an evaluation here - this runs after the page has
        # loaded its rows, and the Readiness write probe would roll every one of them back.
        # No cached answer renders the link hidden; the nav poll fills it in.
        from . import setup_steps
        nav_setup = setup_steps.cached_nav(setup_steps.state_key(recordings=nav_recordings_total))
        # The rest of the menu's badges and the footer's stats, drawn at first paint rather
        # than after the first poll, which left them missing or dashed on a slow load
        # (dev/changelog/1292). Readiness and the stats are the cached answers only, never a
        # measurement, for the same reason as the count above; the alert counts are one
        # grouped COUNT.
        from . import readiness
        from .routes.alerts import _unread_severity_counts
        from .routes.system import cached_system_stats
        nav_readiness = readiness.cached_nav()
        nav_alert_counts = _unread_severity_counts()
        nav_stats = cached_system_stats()
        # Collapsed-sidebar state and wide mode, server-side so <body class="nav-min wide"> is
        # in the first paint - localStorage could only apply them after JS runs, which
        # flashes the wrong layout on every navigation. Two primary-key reads.
        # nav_collapsed is three states: None (never chosen) lets base.html fold the sidebar
        # under 1280 wide by itself (design/standard.md §5.1); True or False is the person's
        # own choice and wins at every width.
        def _json_pref(key):
            row = db.session.get(UserPref, key)
            try:
                return json.loads(row.value) if row and row.value else None
            except ValueError:
                logging.getLogger(__name__).warning(
                    'User pref %r is not valid JSON - treated as never set.', key)
                return None

        def _bool_pref(key):
            value = _json_pref(key)
            return bool(value) if value is not None else None
        nav_collapsed = _bool_pref('nav_collapsed')
        wide_mode = bool(_bool_pref('wide_mode'))
        # The phone's tab bar, server-side for the same reason: a script never swaps it in.
        nav_tab_slots = _nav.tab_choice(_json_pref(_nav.TAB_PREF))
        # The person's theme, written into <head> right after style.css so the first paint is
        # already in its colors (app/themes.py). One primary-key read; the CSS is cached.
        from . import themes as _themes
        theme_css = _themes.css_for(_themes.stored_choice())
        return {
            'app_version': __version__,
            'restart_needed': is_restart_needed(),
            'in_docker': bool(os.environ.get('CHANNELBIN_DOCKER')),
            'display_timezone': get_display_tz_name(),
            # The record dialog's "if the account is full" row names the global answer when
            # nothing narrower is set (app/seat_moves.py).
            'move_when_full_global': _seat_moves.globally_enabled(cfg),
            # Resolved once here off the config this processor has already loaded, so every
            # template and every row inside it bands from the same list without a second
            # read. base.html also serializes it for the browser.
            'health_bands': bands,
            'health_bands_json': _health_bands.bands_payload(bands),
            'display_time_format': get_time_format(),
            'nav_poll_interval_ms': int(nav_poll_seconds) * 1000,
            'nav_recordings_total': nav_recordings_total,
            'nav_setup': nav_setup,
            'nav_readiness': nav_readiness,
            'nav_alert_counts': nav_alert_counts,
            'nav_stats': nav_stats,
            'nav_collapsed': nav_collapsed,
            'wide_mode': wide_mode,
            'nav_tab_slots': nav_tab_slots,
            'theme_css': theme_css,
            # From current_app.config, not a DB query - no per-request I/O added.
            'auth_enabled': bool((current_app.config.get('AUTH') or {}).get('enabled')),
        }

    if start_scheduler:
        from .scheduler import init_scheduler
        init_scheduler(app)
        from .event_categories import queue_at_startup
        queue_at_startup(app)
        from .readiness import start_gpu_trial_at_startup
        start_gpu_trial_at_startup(app, cfg)
        _resume_account_deletes(app)

    return app


def _resume_account_deletes(app):
    """An account delete a stop interrupted is finished on a thread of its own
    (routes/accounts.py::resume_interrupted_deletes(), dev/changelog/2148). No thread when
    none is owed, which is every ordinary start."""
    from .migrations import pending_obligations
    from .routes.accounts import _DELETE_OBLIGATION, resume_interrupted_deletes
    with app.app_context():
        owed = pending_obligations(_DELETE_OBLIGATION)
    if owed:
        import threading
        threading.Thread(target=resume_interrupted_deletes, args=(app,), daemon=True,
                         name='resume-account-deletes').start()


def _resolve_secret_key(cfg):
    """Return a real signing key even when config.yaml still has the shipped default.

    Session-signed CSRF tokens are only as strong as the secret key, and the default
    'change-me-in-production' is public. If the user set their own key in config.yaml,
    that wins; otherwise generate one once and persist it to instance/secret_key
    (0600, gitignored) - deliberately NOT written back into config.yaml, where a
    machine-generated secret invites accidental commits/paste-shares.
    """
    configured = cfg['flask'].get('secret_key')
    if configured and configured != 'change-me-in-production':
        return configured
    import secrets
    key_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'instance', 'secret_key')
    try:
        with open(key_path, 'r') as f:
            key = f.read().strip()
        if key:
            return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    os.makedirs(os.path.dirname(key_path), exist_ok=True)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(key)
    logging.getLogger(__name__).info(
        'flask.secret_key is the shipped default - generated a persistent key at %s', key_path)
    return key


def _alert_app():
    """The app a log record from a context-less thread is alerted against: the one the live
    scheduler was started for, which is the process's own. None for an app built without a
    scheduler (a tool, a test), where such a record stays in the log."""
    from . import scheduler
    return scheduler._app


def _setup_logging(cfg, force=False):
    """Configure the root logger from `cfg`.

    force: tear down the handlers a previous call installed and replace them, rather
    than the no-op logging.basicConfig performs once the root logger has any. Used
    once, for a config migration that moves logging.file on the very boot that
    applies it - see create_app. basicConfig(force=True) also removes the _AlertHandler
    installed below, which is why exactly one is attached afterwards rather than two.
    """
    level = getattr(logging, cfg['logging'].get('level', 'INFO').upper(), logging.INFO)
    # basicConfig ignores `handlers` once the root logger has any, and a file handler opens
    # its file when it is built - so build them only when they will be installed, or each
    # call leaves an open file nothing ever closes (dev/docs/BUGS.md 2026-10-19 @ 04:33:57 PM).
    installs = force or not logging.getLogger().handlers
    log_file = cfg['logging'].get('file') if installs else None
    if not installs:
        handlers = []
    elif log_file:
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        # Rotate to keep dvr.log bounded on long-running installs. max_bytes <= 0
        # opts out (plain FileHandler, grows forever) for anyone who rotates externally.
        max_bytes = cfg['logging'].get('max_bytes', 10485760)
        if max_bytes and max_bytes > 0:
            handlers = [logging.handlers.RotatingFileHandler(
                log_file,
                maxBytes=max_bytes,
                backupCount=cfg['logging'].get('backup_count', 5),
            )]
        else:
            handlers = [logging.FileHandler(log_file)]
    else:
        handlers = [logging.StreamHandler()]

    # In a container, both - and that is not the same either/or the branch above makes.
    # `docker logs` is the only log surface an operator has before the UI is reachable, and
    # the Logs page reads a file and nothing else (app/routes/logs.py::_log_file_path), so
    # picking one silences the other: a fileless container left the Logs page permanently
    # empty while `docker logs` was full, and pointing the app at a file would have emptied
    # `docker logs` instead (dev/changelog/981). Guarded by the env var docker/entrypoint.sh
    # exports rather than applied everywhere, because an install whose process manager
    # already redirects stdout into the same path this writes - which is exactly what
    # restart.sh does on the dev box - would log every line to that file twice.
    if log_file and os.environ.get('CHANNELBIN_DOCKER'):
        handlers.append(logging.StreamHandler())

    logging.basicConfig(
        level=level,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        handlers=handlers,
        force=force,
    )

    # Attached per-handler, not to the root logger: a logger's filters only run for records
    # logged directly to it, so a root-logger filter would miss everything propagating up.
    from .url_utils import CredentialMaskingFilter
    cred_filter = CredentialMaskingFilter()
    for handler in handlers:
        handler.addFilter(cred_filter)

    # Intercept ERROR+ log records and create in-app alerts.
    # The _in_alert guard prevents recursive calls if create_alert itself logs an error.
    _in_alert = threading.local()

    class _AlertHandler(logging.Handler):
        def emit(self, record):
            if getattr(_in_alert, 'active', False):
                return
            # A call site that already raised its own typed alert for this condition marks
            # its record with extra={'already_alerted': True}, and one failure must not
            # produce two alert rows. The record still logs at ERROR - the level describes
            # the log, the marker describes the alert - and what still reaches LOG_ERROR
            # here is an unexpected error no site knew to alert on (dev/changelog/930).
            if getattr(record, 'already_alerted', False):
                return
            # A record from a thread with no app context of its own (APScheduler's loop and
            # its workers log a job's exception outside the job's own context) gets one
            # pushed here, or create_alert() refuses it and the error is never shown
            # (dev/changelog/1590). With no live app there is nothing to write the alert to
            # and the record stays in the log.
            ctx_app = None
            if not has_app_context():
                ctx_app = _alert_app()
                if ctx_app is None:
                    return
            _in_alert.active = True
            try:
                from .alerts import create_alert
                alert_type = 'LOG_CRIT' if record.levelno >= logging.CRITICAL else 'LOG_ERROR'
                kwargs = dict(
                    title=record.getMessage()[:255],
                    body=self.format(record),
                    source=record.name,
                    recording_id=getattr(record, 'recording_id', None),
                )
                if ctx_app is None:
                    create_alert(alert_type, **kwargs)
                else:
                    with ctx_app.app_context():
                        create_alert(alert_type, **kwargs)
            finally:
                _in_alert.active = False

    alert_handler = _AlertHandler()
    alert_handler.setLevel(logging.ERROR)
    # Credentials must be masked before this handler runs - its body goes out to external
    # push services via create_alert() -> enqueue_push().
    alert_handler.addFilter(cred_filter)
    logging.getLogger().addHandler(alert_handler)


def _register_sqlite_pragmas(cache_size_mb, wal_size_limit_mb):
    """Arm WAL, a busy timeout, the page cache and the WAL size limit on every connection.

    Both engines, not just the default one: the background pool talks to the same dvr.db and
    carries the account sync and the index rebuild, so leaving it on SQLite's fail-fast
    busy_timeout=0 would put the fail-fast default on exactly the writers that most need to
    wait one out. APScheduler's separate jobstore engine gets the same treatment in
    scheduler.py, so no writer against dvr.db is left unconfigured.
    """
    from . import kept_facts
    from .db_utils import register_sqlite_pragmas
    for engine in db.engines.values():
        register_sqlite_pragmas(engine, cache_size_mb=cache_size_mb,
                                wal_size_limit_mb=wal_size_limit_mb)
        # Both pools: an answer kept for a page goes old on a write from either.
        kept_facts.watch(engine)


def _configure_sqlite(cache_size_mb, wal_size_limit_mb):
    """Apply the pragmas directly to each engine's pooled connection.

    _register_sqlite_pragmas above already armed the listener for connections opened from
    here on; this covers one that was opened before it.
    """
    from .db_utils import configure_sqlite_pragmas
    for engine in db.engines.values():
        configure_sqlite_pragmas(engine, cache_size_mb=cache_size_mb,
                                 wal_size_limit_mb=wal_size_limit_mb)


def _warn_when_pools_are_exhausted(db_cfg):
    """Make a full pool say so, in its own name, at the moment it fills.

    Both pools, because either running dry is a real event with a different meaning: the UI
    pool full means requests are about to queue, the background pool full means a sync or a
    rebuild is about to. Neither had any voice of its own before dev/changelog/423.
    """
    from .db_utils import BACKGROUND_BIND, warn_when_pool_is_exhausted
    warn_when_pool_is_exhausted(
        db.engines[None], 'UI',
        db_cfg['pool_size'] + db_cfg['max_overflow'])
    warn_when_pool_is_exhausted(
        db.engines[BACKGROUND_BIND], 'background',
        db_cfg['background_pool_size'] + db_cfg['background_max_overflow'])


def _rename_legacy_account_tables():
    """One-time rename: xtream_accounts/xtream_sync_logs -> accounts/account_sync_logs.

    Must run before db.create_all() - otherwise SQLAlchemy creates fresh empty
    tables under the new names while the old, populated tables are still present.
    No-op on a fresh install (old tables don't exist yet) or after the first run
    (new tables already exist).
    """
    conn = db.engine.raw_connection()
    try:
        cur = conn.cursor()
        tables = {r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        if 'xtream_accounts' in tables and 'accounts' not in tables:
            cur.execute('ALTER TABLE xtream_accounts RENAME TO accounts')
        if 'xtream_sync_logs' in tables and 'account_sync_logs' not in tables:
            cur.execute('ALTER TABLE xtream_sync_logs RENAME TO account_sync_logs')
        conn.commit()
    finally:
        conn.close()


def _table_exists(table_name: str) -> bool:
    conn = db.engine.raw_connection()
    try:
        cur = conn.cursor()
        row = cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


SPORTS_FILE_NAMES_REMOVED = ('The setting "Name matched games from TheSportsDB" was removed. Use the '
                             'filename designer to continue using filenames generated with '
                             'TheSportsDB data.')


def _retire_sports_file_names():
    """Remove `sports_data.file_names` from config.yaml, and say so once if it was on.

    v0.40.0 shipped the switch; the filename template's {sports:...} fields replaced it
    (dev/changelog/1498). The app ignores an unknown key, so a user who had it on would find
    matched games named the normal way again with nothing saying why. Removing the key is the
    recorded fact that the alert was raised, so it is raised once; a restored old backup that
    brings the key back raises it again, which is right. A leftover `false` is removed quietly.
    Not a CONFIG_MIGRATIONS step because the alert needs the database, which migrate_config()
    runs before. The alert is raised outside config_write_lock, which is never held while a
    database lock is taken."""
    from .config import config_write_lock, _load_config_file, _write_config_file
    log = logging.getLogger(__name__)
    with config_write_lock:
        raw = _load_config_file(round_trip=True)
        sd = raw.get('sports_data') if raw is not None else None
        if not isinstance(sd, dict) or 'file_names' not in sd:
            return
        was_on = sd.pop('file_names') is True
        _write_config_file(raw)
    log.info('Removed sports_data.file_names from config.yaml (it was %s); the filename '
             "template's TheSportsDB fields replace it", 'on' if was_on else 'off')
    if was_on:
        from .alerts import create_alert
        create_alert('SETTING_REMOVED', title='"Name matched games from TheSportsDB" was removed',
                     body=SPORTS_FILE_NAMES_REMOVED, source='startup')


#: What the IPTV output login moved out of config.yaml is called on the Logins card.
MOVED_LOGIN_NAME = 'Main login'
MAIN_LOGIN_MOVED = (
    'The IPTV output\'s main login is now a row in the Logins card on the IPTV Output page, '
    'called "{name}", with the same username and password, so no IPTV player has to be set up '
    'again. It keeps every channel, the output\'s accounts, playing straight from your IPTV '
    'provider in redirect and mixed mode, and the whole reason when a play is refused. What is '
    'new: it can hold at most {streams} streams at once, which you can change there, and it '
    'follows the same rules as every other login, on the public port too.')
MAIN_LOGIN_DROPPED = (
    'config.yaml held an IPTV output login (username "{username}") that a login on the IPTV '
    'Output page already uses with another password, so it could not be moved there and was '
    'removed. An IPTV player set up with it is refused until it is given that login\'s password, '
    'or a new login.')


def _move_main_output_login():
    """Move `integrations.output_feed.username`/`password` into a row of output_feed_logins and
    remove them from config.yaml (dev/changelog/1781).

    The leaves in config.yaml are the obligation: they leave the file only after the row is
    committed, so a start that dies between the two finds the row (same username and password)
    on the next start, says so in a WARNING, only removes the leaves, and raises the alert the
    first start never reached. The row keeps the pair
    exactly, so no TV is set up again; it gets every channel, the output's accounts, and both
    switches on, which is what the main login had, and a stream limit of "IPTV players at once"
    held to the most a login may have. A pair whose username a row already has with another
    password cannot be moved (a hand-edited config; the page never allowed it) and is dropped
    with an alert. Not a CONFIG_MIGRATIONS step: it writes the database, which migrate_config()
    runs before. The config lock is never held across the database write."""
    from .config import config_write_lock, _load_config_file, _write_config_file, load_config
    from .database import OutputFeedLogin
    from .db_utils import retry_on_locked
    from . import output_feed
    log = logging.getLogger(__name__)
    raw = _load_config_file()
    feed = ((raw or {}).get('integrations') or {}).get('output_feed')
    if not isinstance(feed, dict) or not ({'username', 'password'} & set(feed)):
        return
    username = '' if feed.get('username') is None else str(feed.get('username')).strip()
    password = '' if feed.get('password') is None else str(feed.get('password'))
    low, high = output_feed.MAX_STREAMS_BOUNDS
    try:
        most = int(output_feed.feed_config(load_config()).get('max_viewers') or low)
    except (TypeError, ValueError):
        most = low
    streams = min(high, max(low, most))

    @retry_on_locked()
    def _add_row():
        row = OutputFeedLogin.query.filter_by(username=username).first()
        if row is not None:
            return 'resumed' if row.password == password else 'clash'
        db.session.add(OutputFeedLogin(name=MOVED_LOGIN_NAME, username=username,
                                       password=password, max_streams=streams,
                                       provider_direct=True, full_refusals=True))
        db.session.commit()
        return 'moved'

    outcome = _add_row() if username and password else 'empty'
    with config_write_lock:
        raw = _load_config_file(round_trip=True)
        feed = ((raw or {}).get('integrations') or {}).get('output_feed')
        if isinstance(feed, dict):
            feed.pop('username', None)
            feed.pop('password', None)
            _write_config_file(raw)
    from .alerts import create_alert
    if outcome in ('moved', 'resumed'):
        # The alert is raised after config.yaml is written, so a start that stopped before that
        # never raised it: the retry does, and the leaves being gone keeps it to once.
        create_alert('SETTING_MOVED', title='The IPTV output\'s main login moved to the Logins card',
                     body=MAIN_LOGIN_MOVED.format(name=MOVED_LOGIN_NAME, streams=streams),
                     source='startup')
    if outcome == 'moved':
        log.info('IPTV output: login %s moved from config.yaml into the Logins card as "%s" '
                 '(%d streams at once)', username, MOVED_LOGIN_NAME, streams)
    elif outcome == 'resumed':
        log.warning('IPTV output: login %s was already moved into the Logins card by a start that '
                    'stopped before removing it from config.yaml; removed it from config.yaml now',
                    username)
    elif outcome == 'clash':
        log.warning('IPTV output: login %s in config.yaml is a username another login already uses '
                    'with another password; removed it from config.yaml without moving it', username)
        create_alert('SETTING_REMOVED', title='An IPTV output login in config.yaml was removed',
                     body=MAIN_LOGIN_DROPPED.format(username=username), source='startup')
    elif outcome == 'empty':
        log.info('Removed an empty IPTV output username or password from config.yaml; the logins '
                 'are on the IPTV Output page')
    else:
        raise ValueError(f'Unknown outcome "{outcome}"')


def _ensure_system_health_job():
    """Guarantee the pinned 'TV Guide health check' system OnDemandTestJob row exists, and
    strip the legacy channel_testing schedule keys from config.yaml once it does.

    Migration _m004 creates the row for existing DBs (copying the legacy keys' values),
    but fresh DBs skip migration steps entirely - this covers them with defaults (fresh
    installs have no customized schedule to preserve).

    The key removal can't be a CONFIG_MIGRATIONS step: migrate_config() runs before
    run_migrations() in create_app(), so a config migration would delete the values
    before _m004 could copy them into the row. Removing them here - after migrations,
    idempotently - also self-heals a restored old config backup that reintroduces them.

    Startup-only commit, deliberately outside retry_on_locked (single-threaded, no
    concurrent writer exists yet - same exemption as _seed_default_tags).
    """
    from sqlalchemy import text
    from .config import config_write_lock, _load_config_file, _write_config_file
    from .database import OnDemandTestJob, OD_JOB_STATUS_SCHEDULED
    from .channel_groups import SYSTEM_CHECK_NAME
    log = logging.getLogger(__name__)

    # The TV Guide's own check: a job no group or category owns, whose channels are worked
    # out from the guide (app/check_owner.py, dev/changelog/2259).
    #
    # The existence check is plain SQL rather than an ORM query on purpose: an ORM query
    # compiles cold on every fresh engine (~8ms), and the test suite builds a few thousand
    # apps per run (dev/changelog/1167). The row is only ever CREATED through the ORM below,
    # so the model stays the schema.
    if db.session.execute(text(
            'SELECT id FROM on_demand_test_jobs WHERE is_system = 1 LIMIT 1')).first() is None:
        db.session.add(OnDemandTestJob(
            name=SYSTEM_CHECK_NAME,
            is_system=True,
            status=OD_JOB_STATUS_SCHEDULED,
            recurring=True,
            recur_day=0,
            recur_hour=2,
            recur_minute=0,
            recur_paused=False,
        ))
        db.session.commit()
        log.info('Created the TV Guide health check: %s', SYSTEM_CHECK_NAME)

    # Read through the mtime cache, never a direct yaml.safe_load: an uncached parse here
    # cost every create_app() ~13ms (see app/config.py::_load_config_file). The deep copy it
    # returns is what makes mutating `raw` and rewriting the file below safe. The whole
    # read-modify-write is one unit under config.yaml's own write lock, and the write goes
    # through its one atomic writer - this is a rewrite of the live file like any other,
    # and startup being single-threaded in the past is not a property to keep relying on
    # (dev/changelog/671).
    with config_write_lock:
        raw = _load_config_file(round_trip=True)
        if raw is not None:
            ct = raw.get('channel_testing')
            if isinstance(ct, dict):
                removed = [k for k in ('enabled', 'schedule_hour', 'test_days') if k in ct]
                for k in removed:
                    del ct[k]
                if removed:
                    _write_config_file(raw)
                    log.info('Removed legacy channel_testing schedule keys from config.yaml: %s '
                             '(schedule now lives on the TV Guide health check)',
                             ', '.join(removed))


def _seed_default_tags():
    """One-time seed of the built-in tags on first creation of the tags table. An older
    install got 4k from migration 109 instead (dev/changelog/1395).

    Only runs when the tags table itself didn't exist before this startup's db.create_all()
    - never re-seeds just because the table is empty, so a user who deletes the built-ins
    on purpose doesn't get them back on the next restart.

    Startup-only commits (here and in _migrate_db) are deliberately outside
    retry_on_locked: they run single-threaded before any concurrent writer exists.
    """
    from .database import FOUR_K_TAG_PATTERNS, Tag, TagPattern
    from .ui_constants import preset_color
    log = logging.getLogger(__name__)
    live = Tag(name='live', color=preset_color('Fuchsia'))
    live.patterns.append(TagPattern(pattern='ᴸᶦᵛᵉ'))
    new = Tag(name='new', color=preset_color('Teal'))
    new.patterns.append(TagPattern(pattern='ᴺᵉʷ'))
    uhd = Tag(name='4k', color='#e8b4fb')
    for pattern in FOUR_K_TAG_PATTERNS:
        uhd.patterns.append(TagPattern(pattern=pattern))
    db.session.add(live)
    db.session.add(new)
    db.session.add(uhd)
    db.session.commit()
    log.info('Seeded default tags: live, new, 4k')


def _seed_default_hide_rules():
    """The hide rules for divider rows and for a lineup's repeated headings, once, on the startup that creates the database. An older
    install gets the same rules from migrations 98 and 229 instead, and neither ever runs twice, so a
    rule the user deletes stays deleted. Nothing to recompute: a new database has no channels.

    Startup-only commit, outside retry_on_locked for the same reason as _seed_default_tags."""
    from .channel_hiding import DEFAULT_NAME_GLOBS
    from .database import (ChannelHideRule, HIDE_TARGET_LINEUP_REPEAT,
                           HIDE_TARGET_NAME_GLOB)
    from .lineup_headings import DEFAULT_LIMIT
    for pattern in DEFAULT_NAME_GLOBS:
        db.session.add(ChannelHideRule(target=HIDE_TARGET_NAME_GLOB, pattern=pattern))
    db.session.add(ChannelHideRule(target=HIDE_TARGET_LINEUP_REPEAT, pattern=str(DEFAULT_LIMIT)))
    db.session.commit()
    logging.getLogger(__name__).info('Seeded %d default hide rules for divider rows and headings',
                                     len(DEFAULT_NAME_GLOBS) + 1)


def _ensure_dvr_dir(cfg):
    dvr_dir = cfg['recording']['dvr_output_dir']
    probe = probe_dir(dvr_dir)
    if probe.outcome == PATH_OK:
        return
    if probe.outcome == PATH_MISSING:
        logging.warning(
            'DVR output directory %s does not exist. '
            'Create it with: sudo mkdir -p %s && sudo chown $USER:$USER %s',
            dvr_dir, dvr_dir, dvr_dir,
        )
        return
    # Anything else means the path is there and the problem is elsewhere - creating it
    # is not the fix, and telling the operator to mkdir it is actively misleading. A
    # stale mount is the case this was written for (dev/changelog/723).
    logging.warning('DVR output directory %s', describe_dir_problem(dvr_dir, probe))


def _ensure_image_dirs(cfg):
    from .storage_dirs import SCREENSHOTS, THUMBNAILS, image_dir
    for kind in (THUMBNAILS, SCREENSHOTS):
        path = image_dir(cfg, kind)
        if os.path.isdir(path):
            continue
        try:
            os.makedirs(path, exist_ok=True)
            logging.info('Created %s directory: %s', kind, path)
        except OSError as exc:
            logging.warning('Could not create %s directory %s: %s', kind, path, exc)


def _check_config_file_missing(cfg: dict, fresh: bool):
    """Make a missing config.yaml loud when it looks like an established install, instead
    of letting it be silently absorbed as "run on defaults" (dev/docs/BUGS.md 2026-07-18).

    A fresh clone with no config.yaml and no history is deliberate, documented behavior
    (changelog/185) and must stay silent. `fresh` is `is_fresh_db()`, captured by the
    caller *before* db.create_all() ran - checking dvr.db's existence after create_all()
    would be too late, since create_all() itself creates the file.
    """
    from .config import _CONFIG_PATH
    if os.path.exists(_CONFIG_PATH):
        return

    backups_exist = False
    if fresh:
        from .config_backup import get_backup_dir
        backup_dir = get_backup_dir(cfg)
        try:
            backups_exist = any(
                name.endswith('-channelbin-config-backup.yaml')
                for name in os.listdir(backup_dir)
            )
        except OSError:
            backups_exist = False

    if fresh and not backups_exist:
        return  # fresh install, no file, no history - deliberate (changelog/185)

    evidence = 'an existing database' if not fresh else 'existing config backups'
    log = logging.getLogger(__name__)
    log.error(
        'config.yaml is missing but this looks like an established install (%s found) - '
        'running on pure defaults, which silently reverts any custom output directory or '
        'post-processing settings, and drops file logging + notification tokens, on the '
        'next restart. Restore config.yaml from a backup.',
        evidence,
    )
    from .alerts import create_alert
    create_alert(
        'CONFIG_FILE_MISSING',
        title='config.yaml is missing',
        body=(
            'This looks like an established install (%s found), but config.yaml was not '
            'found on disk at startup. The app is running on pure defaults: any custom '
            'output directory, post-processing, or notification settings revert to their '
            'built-in defaults until config.yaml is restored. Check instance/config-backups/ '
            'for a recent backup.' % evidence
        ),
        source='startup',
    )
