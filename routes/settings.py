"""Page Admin -> Paramètres."""
import re

from flask import Blueprint, jsonify, request

from config import Config
from database import db
from services import app_settings
from services.app_settings import get_or_create
from utils.authz import require_admin
from utils.http import fail
from utils.security import clean_multiline, clean_text, is_safe_url

settings_bp = Blueprint("settings", __name__)
LANGS = {"fr", "en"}
BOOLS = ("system_notifications", "new_manga_notifications", "new_chapter_notifications", "comment_notifications", "auto_logout")
CHOICES = {"accent_color": {"theme", "red", "purple", "blue", "green"}, "sidebar_mode": {"expanded", "compact"}}
NUMBERS = {"session_timeout": (5, 1440), "max_login_attempts": (3, 20)}
_LOGO = re.compile(r"^data:image/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")


def _serialize(s):
    prefs = app_settings.prefs_of(s)
    prefs.pop("sessions_valid_after", None)
    return {**s.to_dict(), **prefs, "site_name": s.app_name, "language": s.default_language or "fr",
            "site_url": s.mini_app_url or "", "maintenance_mode": bool(s.maintenance_mode),
            "session_timeout": str(prefs["session_timeout"]), "max_login_attempts": str(prefs["max_login_attempts"])}


def _apply(s, data):
    # noms envoyés par la page Paramètres -> noms des colonnes
    for front, column in (("site_name", "app_name"), ("language", "default_language"), ("site_url", "mini_app_url")):
        if front in data:
            data[column] = data[front]
    extras = dict(s.extras or {})
    if "app_name" in data:
        name = clean_text(data["app_name"], 100)
        if not name:
            return "Nom invalide"
        s.app_name = name
    for key in ("mini_app_url", "backend_url"):
        if key in data:
            v = data[key]
            if v and not is_safe_url(v):
                return f"{key} invalide (http/https uniquement)"
            setattr(s, key, v or None)
    if "default_language" in data:
        if data["default_language"] not in LANGS:
            return "Langue invalide (fr ou en)"
        s.default_language = data["default_language"]
    for key in ("maintenance_mode", "registration_enabled"):
        if key in data:
            setattr(s, key, bool(data[key]))
    if "description" in data:
        extras["description"] = clean_multiline(data["description"], 500)
    if "maintenance_message" in data:
        extras["maintenance_message"] = clean_multiline(data["maintenance_message"], 500)
    if "logo" in data:
        logo = data["logo"] or ""
        if logo and not (len(logo) <= 200_000 and (_LOGO.match(logo) or is_safe_url(logo, allow_relative=False))):
            return "Logo invalide ou trop lourd"
        extras["logo"] = logo
    for key in BOOLS:
        if key in data:
            extras[key] = bool(data[key])
    for key, allowed in CHOICES.items():
        if key in data:
            if data[key] not in allowed:
                return f"{key} invalide"
            extras[key] = data[key]
    for key, (low, high) in NUMBERS.items():
        if key in data:
            try:
                value = int(data[key])
            except (TypeError, ValueError):
                return f"{key} invalide"
            extras[key] = max(low, min(high, value))
    s.extras = extras              # nouvel objet : SQLAlchemy détecte le changement
    return None


def _update(data=None):
    s = get_or_create()
    was_maintenance = bool(s.maintenance_mode)
    err = _apply(s, dict(data if data is not None else request.get_json(silent=True) or {}))
    if err:
        db.session.rollback()
        return fail(err)
    db.session.commit()
    app_settings.invalidate()
    if bool(s.maintenance_mode) != was_maintenance:
        app_settings.log_event("warning", "Maintenance activée" if s.maintenance_mode else "Maintenance désactivée")
    else:
        app_settings.log_event("info", "Paramètres mis à jour")
    body = _serialize(s)
    return jsonify(success=True, message="Paramètres mis à jour", settings=body, **body)


@settings_bp.get("/")
@require_admin
def get_settings():
    body = _serialize(get_or_create())
    return jsonify(success=True, settings=body, **body)


@settings_bp.put("/")
@require_admin
def put_settings():
    return _update()


@settings_bp.patch("/")
@require_admin
def patch_settings():
    return _update()


@settings_bp.patch("/urls")
@require_admin
def update_urls():
    return _update()


@settings_bp.patch("/maintenance")
@require_admin
def maintenance():
    return _update()


@settings_bp.patch("/language")
@require_admin
def language():
    data = request.get_json(silent=True) or {}
    return _update({"default_language": data.get("language", data.get("default_language"))})


@settings_bp.get("/application")
def application():
    return jsonify(success=True, application={"name": Config.APP_NAME, "version": Config.APP_VERSION})


@settings_bp.get("/telegram")
@require_admin
def telegram():
    return jsonify(success=True, telegram={"bot_username": Config.TELEGRAM_BOT_USERNAME,
                                           "configured": bool(Config.TELEGRAM_BOT_TOKEN),
                                           "channel": Config.REQUIRED_CHANNEL})


@settings_bp.patch("/telegram")
@require_admin
def update_telegram():
    return fail("Le token Telegram se gère uniquement par la variable d'environnement TELEGRAM_BOT_TOKEN", 400)


@settings_bp.get("/status")
def status():
    return jsonify(service="Settings", status="online")
