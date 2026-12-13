"""Réglages enregistrés depuis l'administration + journal système."""
import logging
import time

from config import Config
from database import db
from models.settings import Settings
from models.system_log import SystemLog

log = logging.getLogger("mgfr.settings")

DEFAULTS = {
    "description": "", "logo": "", "accent_color": "theme", "sidebar_mode": "expanded",
    "system_notifications": True, "new_manga_notifications": True, "new_chapter_notifications": True,
    "comment_notifications": True, "auto_logout": False, "session_timeout": 60, "max_login_attempts": 5,
    "maintenance_message": "", "sessions_valid_after": 0,
}
_CACHE = {"at": 0.0, "value": None}
_TTL = 15          # secondes : avec 2 workers, un changement est visible partout au bout de 15 s au plus


def get_or_create():
    s = Settings.query.first()
    if not s:
        s = Settings(app_name=Config.APP_NAME, default_language="fr", registration_enabled=True, maintenance_mode=False)
        db.session.add(s)
        db.session.commit()
    return s


def prefs_of(s):
    return {**DEFAULTS, **((s.extras if s else None) or {})}


def snapshot():
    """Réglages en cache (lus à chaque requête). En cas de panne de base : dernières valeurs connues."""
    now = time.time()
    if _CACHE["value"] is not None and now - _CACHE["at"] < _TTL:
        return _CACHE["value"]
    try:
        s = Settings.query.first()
        value = {**prefs_of(s), "maintenance_mode": bool(s and s.maintenance_mode)}
        _CACHE.update(at=now, value=value)
    except Exception:
        db.session.rollback()
        value = _CACHE["value"] or {**DEFAULTS, "maintenance_mode": False}
    return value


def invalidate():
    _CACHE.update(at=0.0, value=None)


def enabled(key):
    return bool(snapshot().get(key, True))


def log_event(level, title, detail=""):
    """Ajoute une ligne au journal (ne fait jamais échouer l'appelant)."""
    try:
        db.session.add(SystemLog(level=level, title=str(title)[:160], detail=str(detail or "")[:500]))
        db.session.commit()
        oldest_kept = db.session.query(SystemLog.id).order_by(SystemLog.id.desc()).offset(299).limit(1).scalar()
        if oldest_kept:
            SystemLog.query.filter(SystemLog.id < oldest_kept).delete(synchronize_session=False)
            db.session.commit()
    except Exception:
        db.session.rollback()
        log.warning("Journal système : écriture impossible", exc_info=True)
