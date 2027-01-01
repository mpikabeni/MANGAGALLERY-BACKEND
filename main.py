"""Manga Gallery FR - Flask application (canonical entry point, WSGI object: `app`)."""
import importlib
import logging
import threading
import time

from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_jwt_extended import JWTManager, verify_jwt_in_request
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from config import Config, validate_config
from database import db, init_database
from services import app_settings
from utils.authz import current_user, is_admin

# Import every model before create_all / mapper configuration.
from models import (Admin, Chapter, Comment, Favorite, Genre, Manga, Media, Notification, Rating, BroadcastItem, ReadingProgress,  # noqa: F401
                    Report, Role, Settings, Submission, SystemLog, User, UserBlob, UserJob, UserPref)

validate_config()

app = Flask(__name__)
app.config.from_object(Config)
if Config.BACKUP_DATABASE_URL:              # backup database configured: the pool opens its connections through the failover
    import dbfailover
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = dict(Config.SQLALCHEMY_ENGINE_OPTIONS, creator=dbfailover.connect)
app.url_map.strict_slashes = False          # /api/settings and /api/settings/ both work (no redirect on preflight)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # Render sits behind one proxy
logging.basicConfig(level=logging.INFO)

if "*" in Config.CORS_ORIGINS:
    app.logger.warning("CORS_ORIGINS=* : restreins-le au domaine du mini app (ex. https://mangagalleryzone.netlify.app)")
CORS(app, resources={r"/api/*": {"origins": Config.CORS_ORIGINS}, r"/health": {"origins": "*"}},
     supports_credentials=False, allow_headers=["Authorization", "Content-Type"], max_age=600)

jwt = JWTManager(app)
init_database(app)


# ------------------------------------------------------------------ JWT errors -> consistent JSON
@jwt.unauthorized_loader
def _missing(reason):
    return jsonify(success=False, message="Authentification requise", code="UNAUTHORIZED"), 401


@jwt.invalid_token_loader
def _invalid(reason):
    return jsonify(success=False, message="Session invalide", code="INVALID_TOKEN"), 401


@jwt.expired_token_loader
def _expired(header, payload):
    return jsonify(success=False, message="Session expirée", code="TOKEN_EXPIRED"), 401


@jwt.token_in_blocklist_loader
def _is_revoked(header, payload):
    """Bouton « Déconnecter toutes les sessions »."""
    try:
        return int(payload.get("iat", 0)) < int(app_settings.snapshot().get("sessions_valid_after", 0))
    except Exception:
        return False


@jwt.revoked_token_loader
def _revoked(header, payload):
    return jsonify(success=False, message="Session expirée", code="TOKEN_REVOKED"), 401


@app.before_request
def _maintenance_guard():
    """En maintenance, seuls les administrateurs peuvent continuer à utiliser l'API (même avec une session déjà ouverte)."""
    path = request.path
    open_paths = ("/api/auth", "/api/config", "/api/telegram", "/api/system/health")
    if request.method == "OPTIONS" or not path.startswith("/api/") or path.startswith(open_paths):
        return None
    if request.method == "GET" and path.startswith(("/api/uploads/", "/api/media/")):
        return None
    settings = app_settings.snapshot()
    if not settings["maintenance_mode"]:
        return None
    try:
        verify_jwt_in_request(optional=True)
        if is_admin(current_user()):
            return None
    except Exception:
        db.session.rollback()
    message = settings.get("maintenance_message") or "Maintenance en cours."
    return jsonify(success=False, message=message, code="MAINTENANCE", maintenance_message=settings.get("maintenance_message")), 503


# ------------------------------------------------------------------ blueprints
# Each module is loaded on its own: if ONE file is missing or broken (for instance a half-uploaded deployment), only its
# routes are disabled, the rest of the API keeps running, and /health tells which module failed and why.
FAILED_MODULES = {}
for module, prefix in [
    ("auth", "auth"), ("mangas", "mangas"), ("chapters", "chapters"), ("genres", "genres"), ("users", "users"),
    ("comments", "comments"), ("notifications", "notifications"), ("statistics", "statistics"), ("reports", "reports"),
    ("media", "media"), ("uploads", "uploads"), ("mangadex", "mangadex"), ("catalog", "catalog"), ("roles", "roles"), ("settings", "settings"),
    ("system", "system"), ("maintenance", "maintenance"), ("security", "security"), ("telegram", "telegram"), ("library", "library"), ("ratings", "ratings"), ("premium", "premium"), ("submissions", "submissions"),
]:
    try:
        blueprint = getattr(importlib.import_module(f"routes.{module}"), f"{module}_bp")
        app.register_blueprint(blueprint, url_prefix=f"/api/{prefix}")
    except Exception as exc:
        FAILED_MODULES[module] = f"{type(exc).__name__}: {str(exc)[:160]}"
        app.logger.error("Module routes.%s NOT loaded -> %s", module, FAILED_MODULES[module], exc_info=True)


app.config["FAILED_MODULES"] = FAILED_MODULES


# ------------------------------------------------------------------ public endpoints
@app.get("/api/config")
def public_config():
    """Everything the mini app needs before the user is authenticated (nothing sensitive)."""
    language, maintenance = "fr", False
    name, prefs = Config.APP_NAME, app_settings.DEFAULTS
    try:
        s = Settings.query.first()
        if s:
            language, maintenance = s.default_language or "fr", bool(s.maintenance_mode)
            name, prefs = s.app_name or name, app_settings.prefs_of(s)
    except Exception:
        db.session.rollback()
    return jsonify(success=True, app_name=name, description=prefs["description"], logo=prefs["logo"],
                   maintenance_message=prefs["maintenance_message"], version=Config.APP_VERSION,
                   channel=Config.REQUIRED_CHANNEL if Config.CHANNEL_GATE else None,
                   channel_url=("https://t.me/" + Config.REQUIRED_CHANNEL.lstrip("@")) if Config.CHANNEL_GATE else None,
                   adult_space="La Sainte Culture", referrals_required=Config.REFERRALS_REQUIRED,
                   default_language=language if language in ("fr", "en") else "fr", languages=["fr", "en"],
                   maintenance=maintenance, password_login=Config.ADMIN_PASSWORD_LOGIN,
                   bot_username=Config.TELEGRAM_BOT_USERNAME or None, mini_app_url=Config.TELEGRAM_MINI_APP_URL or None)


@app.get("/health")
def health():
    try:
        db.session.execute(db.text("SELECT 1"))
        ok = True
    except Exception:
        db.session.rollback()
        ok = False
    body = dict(status="online" if ok else "degraded", application=Config.APP_NAME,
                version=Config.APP_VERSION, database="online" if ok else "offline")
    try:
        missing = _missing_columns() if ok else {}
    except Exception:
        missing = {}
    if Config.BACKUP_DATABASE_URL:
        import dbfailover
        body["database_active"] = dbfailover.active()            # "primary" or "backup"
        if dbfailover.active() == "backup":
            body["status"] = "degraded"                            # still serving, but from the backup database
    if missing:
        body["status"] = "degraded"
        body["missing_columns"] = missing            # e.g. {"chapters": ["source"]}: restart the service to heal it
    if FAILED_MODULES:
        body["status"] = "degraded"
        body["failed_modules"] = FAILED_MODULES      # e.g. {"mangadex": "ModuleNotFoundError: No module named 'services.mangadex'"}
    return jsonify(body), 200 if ok else 503


# ------------------------------------------------------------------ errors
@app.errorhandler(HTTPException)
def http_error(err):
    return jsonify(success=False, message=err.description or err.name), err.code


@app.errorhandler(Exception)
def unhandled(err):
    db.session.rollback()
    app.logger.exception("Unhandled application error")
    app_settings.log_event("error", "Erreur serveur", f"{request.method} {request.path} : {type(err).__name__}")
    return jsonify(success=False, message="Internal server error"), 500


@app.after_request
def secure_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    if Config.APP_ENV == "production":
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if not resp.headers.get("Cache-Control"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------------------ tables / schema / bot
# Everything below is idempotent: it creates what is missing and never touches existing data, so there is no
# manual "init-db" step any more (a fresh database used to answer 500 on every request until someone ran it).
def _column_default_sql(col):
    """DEFAULT clause for a column added to an existing table (so NOT NULL columns can be added safely)."""
    sd = col.server_default
    if sd is not None and isinstance(getattr(sd, "arg", None), str):
        return " DEFAULT '" + sd.arg.replace("'", "''") + "'"
    d = col.default
    if d is not None and getattr(d, "is_scalar", False):
        v = d.arg
        if isinstance(v, bool):
            return " DEFAULT " + ("TRUE" if v else "FALSE")
        if isinstance(v, (int, float)):
            return f" DEFAULT {v}"
        if isinstance(v, str):
            return " DEFAULT '" + v.replace("'", "''") + "'"
    return ""


def _missing_columns():
    """{table: [columns]} that the models define but the database does not have."""
    from sqlalchemy import inspect
    insp, out = inspect(db.engine), {}
    for table in db.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        lacking = [c.name for c in table.columns if c.name not in have]
        if lacking:
            out[table.name] = lacking
    return out


def _heal_schema():
    """db.create_all() creates missing TABLES but never adds a column to an existing table. Every release that adds a
    model column would therefore break every query on that table (500 on all pages). This adds what is missing, for
    any table / any column, on PostgreSQL and SQLite, without touching data. Idempotent, safe with several workers."""
    from sqlalchemy import text
    missing_now = _missing_columns()
    for table_name, lacking in missing_now.items():
        table = db.metadata.tables[table_name]
        for name in lacking:
            col = table.columns[name]
            default = _column_default_sql(col)
            not_null = " NOT NULL" if (not col.nullable and default) else ""
            ddl = col.type.compile(dialect=db.engine.dialect)
            try:
                with db.engine.begin() as conn:
                    conn.execute(text(f'ALTER TABLE "{table_name}" ADD COLUMN "{name}" {ddl}{default}{not_null}'))
                app.logger.warning("Schema healed: added column %s.%s", table_name, name)
            except Exception as exc:
                app.logger.warning("Schema: could not add %s.%s (%s)", table_name, name, str(exc).splitlines()[0][:140])
    if "announced_at" in missing_now.get("mangas", []):
        try:                                      # titles that already exist were published before: never announce them
            with db.engine.begin() as conn:
                conn.execute(text("UPDATE mangas SET announced_at = COALESCE(created_at, CURRENT_TIMESTAMP) WHERE announced_at IS NULL"))
        except Exception as exc:
            app.logger.warning("announced_at backfill failed: %s", str(exc).splitlines()[0][:140])
    for index, table_name, column in [("ix_mangas_section", "mangas", "section"), ("ix_mangas_content_type", "mangas", "content_type"),
                                      ("ix_mangas_external_id", "mangas", "external_id")]:
        try:
            with db.engine.begin() as conn:
                conn.execute(text(f'CREATE INDEX IF NOT EXISTS {index} ON {table_name} ({column})'))
        except Exception:
            pass


def _prepare_database():
    with app.app_context():
        try:
            db.create_all()
        except Exception:  # another gunicorn worker may be creating them at the same time
            db.session.rollback()
            app.logger.warning("create_all skipped (concurrent start?)")
        try:
            _heal_schema()
        except Exception:
            db.session.rollback()
            app.logger.exception("Schema upgrade failed")
        try:
            from services import genres as genres_service
            genres_service.backfill()                 # genres written at the end of old synopses become real genres (once)
        except Exception:
            db.session.rollback()
            app.logger.exception("Genres backfill failed")
        finally:
            # gunicorn imports this module in the master process BEFORE forking the workers. A pooled SSL connection
            # opened here would be inherited by every worker -> "SSL error: decryption failed or bad record mac".
            # Closing the pool makes each worker open its own connections.
            db.session.remove()
            db.engine.dispose()


def _bot_boot():
    """Register the Telegram webhook + commands + menu button, with retries (Render may still be starting)."""
    from services.telegram_service import ensure_webhook, setup_bot
    for attempt in range(1, 5):
        try:
            url = ensure_webhook()
            setup_bot()
            app.logger.info("Telegram bot ready - webhook: %s", url)
            return
        except Exception as exc:
            app.logger.warning("Telegram setup attempt %s/4 failed: %s", attempt, exc)
            time.sleep(4 * attempt)
    app.logger.error("Telegram setup failed. Open /api/telegram/health to see what is wrong.")


def _coming_soon_loop():
    """Every COMING_SOON_CHECK_HOURS: release the "Bientôt" titles whose chapters are now complete in VF. The first run waits 10 minutes
    so no database connection is opened before gunicorn has forked its workers."""
    time.sleep(600)
    while True:
        try:
            from routes.mangadex import _import_lock, release_ready
            with app.app_context():
                if _import_lock.acquire(blocking=False):
                    try:
                        released = release_ready()
                        if released:
                            app.logger.warning("Coming soon -> released: %s", ", ".join(released))
                    finally:
                        _import_lock.release()
                db.session.remove()
        except Exception:
            app.logger.exception("Coming-soon check failed")
        time.sleep(max(1, Config.COMING_SOON_CHECK_HOURS) * 3600)


def _db_sync_loop():
    """Every DB_SYNC_HOURS: copy the primary database into the backup (only while the primary is the active database)."""
    import random
    time.sleep(900 + random.randint(0, 600))          # after gunicorn forked its workers; jitter so the two workers do not start together
    while True:
        try:
            from services import dbsync
            res = dbsync.sync_to_backup(prune=True)
            if res.get("skipped"):
                app.logger.info("Backup sync skipped: %s", res["skipped"])
        except Exception:
            app.logger.exception("Backup sync loop failed")
        time.sleep(max(1, Config.DB_SYNC_HOURS) * 3600)


# The bot does not need the database: start its registration first so a database hiccup can never keep it silent.
if Config.BOT_AUTO_SETUP and Config.TELEGRAM_BOT_TOKEN:
    threading.Thread(target=_bot_boot, name="telegram-boot", daemon=True).start()
_prepare_database()
if Config.COMING_SOON_CHECK_HOURS > 0:
    threading.Thread(target=_coming_soon_loop, name="coming-soon", daemon=True).start()
if Config.BACKUP_DATABASE_URL and Config.DB_SYNC_HOURS > 0:
    threading.Thread(target=_db_sync_loop, name="db-sync", daemon=True).start()


@app.cli.command("init-db")
def init_db_command():
    db.create_all()
    print("Tables créées.")


if __name__ == "__main__":
    app.run(host=Config.HOST, port=Config.PORT, debug=Config.DEBUG)
