"""Routes called by the "Maintenance" buttons of Admin -> Paramètres (they used to answer 404 because only /api/system existed).

There is no application cache in this backend, so "clear the cache" and "refresh" only confirm that the database session is healthy.
"""
import threading

from flask import Blueprint, jsonify

from config import Config

from database import db
from services import app_settings
from utils.authz import require_admin, require_owner

maintenance_bp = Blueprint("maintenance", __name__)


def _check_database():
    db.session.rollback()
    db.session.execute(db.text("SELECT 1"))


def clear_caches():
    """Caches en mémoire du worker : réglages, membres du canal, planning."""
    from services import schedule, telegram_service
    app_settings.invalidate()
    telegram_service._MEMBER_CACHE.clear()
    schedule._CACHE.clear()


@maintenance_bp.post("/cache/clear")
@require_admin
def clear_cache():
    _check_database()
    clear_caches()
    app_settings.log_event("success", "Cache vidé")
    return jsonify(success=True, message="Cache vidé.")


@maintenance_bp.post("/refresh")
@require_admin
def refresh():
    _check_database()
    clear_caches()
    return jsonify(success=True, message="Données actualisées.")


@maintenance_bp.get("/database")
@require_admin
def database_status():
    """Which database is serving (primary / backup) and how the last backup copy went."""
    import dbfailover
    from services import dbsync
    return jsonify(success=True, **dbfailover.status(), last_sync=dbsync.LAST, sync_every_hours=Config.DB_SYNC_HOURS)


@maintenance_bp.post("/database/sync")
@require_owner
def database_sync():
    """Start a primary -> backup copy now (runs in the background: it can take minutes; read GET /database for the result)."""
    import dbfailover
    from services import dbsync
    if not Config.BACKUP_DATABASE_URL:
        return jsonify(success=False, message="Aucune base de secours configurée (BACKUP_DATABASE_URL)."), 400
    if dbfailover.active() == "backup":
        return jsonify(success=False, message="La base de secours est la base active : copie vers elle interdite."), 409
    if dbsync.LAST["running"]:
        return jsonify(success=False, message="Une copie est déjà en cours."), 409
    threading.Thread(target=dbsync.sync_to_backup, kwargs={"prune": True}, name="db-sync-manual", daemon=True).start()
    return jsonify(success=True, message="Copie vers la base de secours lancée."), 202
