"""Page Admin -> Système."""
import os
import platform
import threading
import time
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify

from config import Config
from database import db
from models.system_log import SystemLog
from services import app_settings
from utils.authz import require_admin, require_owner
from utils.http import fail

system_bp = Blueprint("system", __name__)
START = time.time()


def _read(path):
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _cpu_percent():
    """CPU du conteneur (cgroup v2, comme sur Render) sur 0,2 s ; sinon charge de la machine."""
    def usage():
        for line in _read("/sys/fs/cgroup/cpu.stat").splitlines():
            if line.startswith("usage_usec"):
                return int(line.split()[1])
        return None
    a = usage()
    if a is not None:
        time.sleep(0.2)
        b = usage()
        quota = _read("/sys/fs/cgroup/cpu.max").split()
        cpus = int(quota[0]) / int(quota[1]) if len(quota) == 2 and quota[0] != "max" else (os.cpu_count() or 1)
        return min(100, round((b - a) / (200_000 * cpus) * 100, 1))
    try:
        return min(100, round(os.getloadavg()[0] / (os.cpu_count() or 1) * 100, 1))
    except (OSError, AttributeError):
        return 0


def _memory_percent():
    used, limit = _read("/sys/fs/cgroup/memory.current"), _read("/sys/fs/cgroup/memory.max")
    if used.isdigit() and limit.isdigit() and int(limit):
        return min(100, round(int(used) * 100 / int(limit), 1))
    info = {k: int(v.split()[0]) for k, v in (l.split(":", 1) for l in _read("/proc/meminfo").splitlines())}
    if info.get("MemTotal"):
        return round((1 - info.get("MemAvailable", 0) / info["MemTotal"]) * 100, 1)
    return 0


def _database():
    t0 = time.time()
    try:
        db.session.execute(db.text("SELECT 1"))
        ms = (time.time() - t0) * 1000
        version = ""
        if db.engine.dialect.name == "postgresql":
            version = db.session.execute(db.text("SHOW server_version")).scalar().split()[0]
        return True, ms, version
    except Exception:
        db.session.rollback()
        return False, 0, ""


def _storage():
    try:
        from routes.uploads import storage_usage
        return storage_usage()
    except Exception:
        db.session.rollback()
        return None


@system_bp.get("/info")
@require_admin
def info():
    import dbfailover
    ok, ms, db_version = _database()
    usage = _storage()
    percent = usage["percent"] if usage else 0
    storage_state = "offline" if not usage else "warning" if usage["level"] != "ok" else "online"
    failed = current_app.config.get("FAILED_MODULES") or {}
    svc = lambda name, desc, icon, status: {"name": name, "description": desc, "icon": icon, "status": status}
    services = [
        svc("Serveur principal", "Modules en erreur : " + ", ".join(failed) if failed else "Application Manga Gallery FR",
            "server", "warning" if failed else "online"),
        svc("Base de données", "Base de secours active" if Config.BACKUP_DATABASE_URL and dbfailover.active() == "backup"
            else "Stockage des données", "database", "online" if ok else "offline"),
        svc("Bot Telegram", "Token configuré" if Config.TELEGRAM_BOT_TOKEN else "TELEGRAM_BOT_TOKEN manquant",
            "send", "online" if Config.TELEGRAM_BOT_TOKEN else "offline"),
        svc("Stockage médias", f"{percent} % utilisé", "image", storage_state),
        svc("Base de secours", "Configurée" if Config.BACKUP_DATABASE_URL else "Non configurée (facultatif)",
            "database-backup", "online" if Config.BACKUP_DATABASE_URL else "warning"),
    ]
    logs = [l.to_dict() for l in SystemLog.query.order_by(SystemLog.id.desc()).limit(50).all()] if ok else []
    return jsonify(success=True, system={
        "server": {"status": "online", "uptime": int(time.time() - START)},
        "database": {"status": "online" if ok else "offline", "version": db_version},
        "api": {"status": "warning" if failed else "online", "response_time": max(1, ms)},
        "storage": {"status": storage_state, "used_percentage": percent},
        "resources": {"cpu": _cpu_percent(), "memory": _memory_percent(), "disk": percent},
        "application": {"version": Config.APP_VERSION, "api_version": "1", "environment": Config.APP_ENV,
                        "server_version": "Python " + platform.python_version(), "database_version": db_version,
                        "started_at": datetime.fromtimestamp(START, timezone.utc).isoformat()},
        "services": services,
        "logs": logs,
    })


@system_bp.get("/health")
def health():
    ok = _database()[0]
    return jsonify(success=ok, database="online" if ok else "offline"), 200 if ok else 503


@system_bp.get("/cache")
@require_admin
def cache():
    return jsonify(success=True, cache={"enabled": True, "status": "memory"})


@system_bp.post("/cache/clear")
@require_admin
def clear_cache():
    from routes.maintenance import clear_caches
    clear_caches()
    app_settings.log_event("success", "Cache vidé")
    return jsonify(success=True, message="Cache vidé.")


@system_bp.post("/check")
@require_admin
def check():
    from services.telegram_service import diagnose
    problems = []
    if not _database()[0]:
        problems.append("Base de données injoignable")
    problems += diagnose().get("problems", [])
    problems += [f"Module {name} non chargé : {err}" for name, err in (current_app.config.get("FAILED_MODULES") or {}).items()]
    usage = _storage()
    if usage and usage["level"] != "ok":
        problems.append(f"Stockage à {usage['percent']} %")
    message = " · ".join(problems) if problems else "Tout fonctionne : base, bot, modules et stockage."
    app_settings.log_event("warning" if problems else "success", "Vérification du système", message)
    if problems:
        return fail(message, 409)
    return jsonify(success=True, message=message)


@system_bp.post("/services/restart")
@require_admin
def restart_services():
    """Relance ce qui peut l'être sans redémarrer l'hébergeur : connexions à la base, caches, webhook et commandes du bot."""
    from routes.maintenance import clear_caches
    from services.telegram_service import TelegramError, ensure_webhook, setup_bot
    db.session.remove()
    db.engine.dispose()
    clear_caches()
    if Config.TELEGRAM_BOT_TOKEN:
        try:
            ensure_webhook()
            setup_bot()
        except TelegramError as exc:
            app_settings.log_event("error", "Relance du bot impossible", str(exc))
            return fail(f"Base reconnectée, mais le bot n'a pas pu être relancé : {exc}", 502)
    app_settings.log_event("success", "Services relancés", "Base reconnectée, caches vidés, bot reconfiguré")
    return jsonify(success=True, message="Services relancés.")


@system_bp.post("/backup")
@require_owner
def backup():
    import dbfailover
    from services import dbsync
    if not Config.BACKUP_DATABASE_URL:
        return fail("Aucune base de secours : ajoute BACKUP_DATABASE_URL sur Render (une 2e base PostgreSQL).", 400)
    if dbfailover.active() == "backup":
        return fail("La base de secours est la base active : copie vers elle interdite.", 409)
    if dbsync.LAST["running"]:
        return fail("Une copie est déjà en cours.", 409)
    threading.Thread(target=dbsync.sync_to_backup, kwargs={"prune": True}, name="db-sync-manual", daemon=True).start()
    app_settings.log_event("info", "Sauvegarde lancée", "Copie vers la base de secours")
    return jsonify(success=True, message="Copie vers la base de secours lancée.")


@system_bp.post("/logs/clear")
@require_admin
def clear_logs():
    SystemLog.query.delete()
    db.session.commit()
    return jsonify(success=True, message="Journal effacé.")


@system_bp.post("/backup/restore")
@require_owner
def restore():
    return jsonify(success=False, message="Restauration via l'hébergeur PostgreSQL"), 501


@system_bp.post("/restart")
@require_owner
def restart():
    return jsonify(success=False, message="Le redémarrage complet se fait depuis Render"), 501


@system_bp.get("/status")
def status():
    return jsonify(service="System", status="online")
