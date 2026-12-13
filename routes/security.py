"""Boutons « Sécurité » d'Admin -> Paramètres (propriétaire uniquement)."""
import time

from flask import Blueprint, jsonify

from database import db
from services import app_settings
from utils.authz import require_owner

security_bp = Blueprint("security", __name__)


def _save(changes):
    s = app_settings.get_or_create()
    s.extras = {**(s.extras or {}), **changes}
    db.session.commit()
    app_settings.invalidate()


@security_bp.post("/logout-all")
@require_owner
def logout_all():
    """Toute session ouverte avant maintenant est refusée (voir token_in_blocklist_loader dans main.py)."""
    _save({"sessions_valid_after": int(time.time())})
    app_settings.log_event("warning", "Toutes les sessions ont été déconnectées")
    return jsonify(success=True, message="Toutes les sessions ont été déconnectées.")


@security_bp.post("/reset")
@require_owner
def reset():
    _save({k: app_settings.DEFAULTS[k] for k in ("auto_logout", "session_timeout", "max_login_attempts")})
    app_settings.log_event("warning", "Réglages de sécurité réinitialisés")
    return jsonify(success=True, message="Réglages de sécurité réinitialisés.")
