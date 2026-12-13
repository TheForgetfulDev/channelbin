"""The theme dialog's routes: what is chosen, a preview of a choice, saving it, and reading a
pasted base16 scheme. The map itself is `app/themes.py`; these only carry its answers."""
import json

from flask import Blueprint, jsonify, request

from .. import themes
from ..database import UserPref, db
from ..db_utils import retry_on_locked

theme_bp = Blueprint('theme', __name__)


def _posted_choice():
    """The posted choice, cleaned; (choice, problems) as `themes.normalize` gives them."""
    payload = request.get_json(silent=True) or {}
    return themes.normalize(payload.get('choice'))


@theme_bp.route('/api/theme', methods=['GET'])
def get_theme():
    return jsonify({'success': True, **themes.catalog(themes.stored_choice())})


@theme_bp.route('/api/theme/preview', methods=['POST'])
def preview_theme():
    """The dialog's live preview: every theme's picture and the page's CSS for a choice not
    saved yet. A part that cannot be used is left out, as a stored one would be."""
    choice, _problems = _posted_choice()
    return jsonify({'success': True, **themes.catalog(choice)})


@theme_bp.route('/api/theme', methods=['POST'])
def save_theme():
    choice, problems = _posted_choice()
    if problems:
        return jsonify({'error': f'That theme could not be saved: {", ".join(problems)} could not be read.'}), 400

    @retry_on_locked()
    def _save_theme_and_commit():
        row = db.session.get(UserPref, themes.PREF_KEY)
        if row is None:
            row = UserPref(key=themes.PREF_KEY)
            db.session.add(row)
        row.value = json.dumps(choice)
        db.session.commit()

    _save_theme_and_commit()
    return jsonify({'success': True, 'choice': choice, 'css': themes.css_for(choice)})


@theme_bp.route('/api/theme/scheme', methods=['POST'])
def read_scheme():
    """A pasted base16 scheme, read and checked but not saved: it joins the person's choice
    when they save the dialog."""
    payload = request.get_json(silent=True) or {}
    try:
        scheme = themes.parse_scheme(payload.get('yaml'))
    except themes.SchemeError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'success': True, 'scheme': scheme})
