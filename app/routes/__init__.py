from .recordings import recordings_bp
from .dashboard import dashboard_bp
from .settings import settings_bp
from .accounts import accounts_bp
from .providers import providers_bp
from .guide import guide_bp
from .channel_tests import channel_tests_bp
from .channels import channels_bp
from .system import system_bp
from .jobs import jobs_bp
from .logs import logs_bp
from .alerts import alerts_bp
from .profiles import profiles_bp
from .health_check_profiles import health_check_profiles_bp
from .tags import tags_bp
from .channel_collections import channel_collections_bp
from .channel_groups import channel_groups_bp
from .channel_search import channel_search_bp
from .channel_hide_rules import channel_hide_rules_bp
from .auth import auth_bp
from .ha import ha_bp
from .ai_mcp import mcp_bp
from .ai_mcp_page import ai_mcp_page_bp
from .output_feed import output_feed_bp
from .player_api import player_api_bp
from .preview import preview_bp
from .auto_rules import auto_rules_bp
from .setup import setup_bp
from .epg_manager import epg_manager_bp
from .sports import sports_bp
from .iptv_output import iptv_output_bp
from .replacements import replacements_bp
from .long_jobs import long_jobs_bp
from .theme import theme_bp


def register_blueprints(app):
    app.register_blueprint(preview_bp)
    app.register_blueprint(recordings_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(accounts_bp)
    app.register_blueprint(providers_bp)
    app.register_blueprint(guide_bp)
    app.register_blueprint(channel_tests_bp)
    app.register_blueprint(channels_bp)
    app.register_blueprint(system_bp)
    app.register_blueprint(jobs_bp)
    app.register_blueprint(logs_bp)
    app.register_blueprint(alerts_bp)
    app.register_blueprint(profiles_bp)
    app.register_blueprint(health_check_profiles_bp)
    app.register_blueprint(tags_bp)
    app.register_blueprint(channel_collections_bp)
    app.register_blueprint(auto_rules_bp)
    app.register_blueprint(sports_bp)
    app.register_blueprint(channel_groups_bp)
    app.register_blueprint(channel_search_bp)
    app.register_blueprint(channel_hide_rules_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(ha_bp)
    # Always registered, gated per request: off answers 404 and loads nothing (ai_mcp.py).
    app.register_blueprint(mcp_bp)
    # Always registered, gated per request, so turning the feed on needs no restart and a
    # URL that answers 401 while it is off is indistinguishable from a wrong password
    # (DESIGN-output-feed.md 6.3).
    app.register_blueprint(output_feed_bp)
    # Always registered, gated per request: off answers 404 (player_api.py).
    app.register_blueprint(player_api_bp)
    app.register_blueprint(setup_bp)
    app.register_blueprint(epg_manager_bp)
    app.register_blueprint(iptv_output_bp)
    app.register_blueprint(ai_mcp_page_bp)
    app.register_blueprint(replacements_bp)
    app.register_blueprint(long_jobs_bp)
    app.register_blueprint(theme_bp)
