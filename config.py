"""Manga Gallery FR - configuration (everything comes from environment variables)."""
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

APP_NAME = "Manga Gallery FR"
APP_VERSION = "Finale"         # single source of truth for the displayed version
REQUIRED_CHANNEL = "@Nexa_CG"  # users must join this channel before using the mini app (set REQUIRED_CHANNEL=off to disable)
FRONTEND_URL = "https://mangagalleryzone.netlify.app"             # the mini app (Netlify)
BACKEND_URL = "https://mangagallery-backend-8d98.onrender.com"     # this API (Render)


def _bool(name, default="false"):
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _int(name, default=None):
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"{name} doit être un nombre entier")


def normalize_db_url(raw):
    """Any PostgreSQL address (Prisma Postgres, Render, Neon...) -> SQLAlchemy + psycopg3 address.

    Prisma Postgres is plain PostgreSQL over TCP: use the string of the Prisma Console (direct: db.prisma.io, pooled: pooled.db.prisma.io).
    The hosted Accelerate address (prisma+postgres://) is an HTTP API and cannot be used here. SSL is mandatory at Prisma:
    sslmode=require is added when missing, and an empty database name becomes "postgres".
    """
    url = (raw or "").strip()
    if not url:
        return ""
    if url.startswith("prisma+postgres://"):
        raise RuntimeError("L'adresse prisma+postgres:// (Accelerate) ne fonctionne pas avec ce backend. Dans la console Prisma, copie l'adresse "
                           "TCP : postgres://USER:PASSWORD@db.prisma.io:5432/postgres?sslmode=require")
    # Render/Heroku give postgres:// or postgresql:// ; SQLAlchemy + psycopg3 needs the driver name.
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    parts = urlsplit(url)
    if (parts.hostname or "").endswith("prisma.io"):
        query = parts.query if "sslmode=" in parts.query else (parts.query + "&" if parts.query else "") + "sslmode=require"
        url = urlunsplit((parts.scheme, parts.netloc, parts.path if parts.path not in ("", "/") else "/postgres", query, parts.fragment))
    return url


def _database_url():
    return normalize_db_url(os.getenv("DATABASE_URL", ""))


def engine_options(url):
    opts = {"pool_pre_ping": True, "pool_recycle": 280}
    if url.startswith("postgresql"):
        # prepare_threshold=None: no server-side prepared statements, which a connection pooler (pooled.db.prisma.io) does not allow.
        opts.update(pool_size=5, max_overflow=5, connect_args={"prepare_threshold": None, "connect_timeout": 10})
    return opts


class Config:
    # ---- application
    APP_NAME = APP_NAME
    APP_VERSION = APP_VERSION
    APP_ENV = os.getenv("APP_ENV", "development")
    DEBUG = APP_ENV == "development"
    HOST = os.getenv("HOST", "0.0.0.0")
    PORT = _int("PORT", 5000)
    AUTO_CREATE_TABLES = True   # tables are created / completed automatically at startup (never touches existing data)
    API_PREFIX = "/api"

    # ---- secrets
    SECRET_KEY = os.getenv("SECRET_KEY", "")
    JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "")
    JWT_ACCESS_TOKEN_EXPIRES = _int("JWT_ACCESS_MINUTES", 60) * 60
    JWT_REFRESH_TOKEN_EXPIRES = _int("JWT_REFRESH_DAYS", 14) * 86400

    # ---- database
    DATABASE_URL = _database_url()
    SQLALCHEMY_DATABASE_URI = DATABASE_URL
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = engine_options(DATABASE_URL)

    # ---- backup database ("base secours"): any other PostgreSQL. Empty = no backup, no failover.
    BACKUP_DATABASE_URL = normalize_db_url(os.getenv("BACKUP_DATABASE_URL", ""))
    DB_SYNC_HOURS = _int("DB_SYNC_HOURS", 6) or 0      # copy primary -> backup every N hours (0 = never, button / script only)
    DB_FAILOVER_TRIES = min(5, max(1, _int("DB_FAILOVER_TRIES", 3) or 3))   # failed connection attempts on the primary before switching

    # ---- uploads / pagination
    MAX_CONTENT_LENGTH = 250 * 1024 * 1024   # chapters are uploaded as PDF / CBZ / many images
    ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
    MEDIA_UPLOAD_DIR = os.getenv("MEDIA_UPLOAD_DIR", str(BASE_DIR / "uploads"))
    DEFAULT_PAGE_SIZE = _int("DEFAULT_PAGE_SIZE", 20)
    MAX_PAGE_SIZE = _int("MAX_PAGE_SIZE", 100)

    # ---- CORS (comma separated list of origins)
    CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", FRONTEND_URL).split(",") if o.strip()]

    # ---- Telegram
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    TELEGRAM_BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@")
    TELEGRAM_MINI_APP_URL = os.getenv("TELEGRAM_MINI_APP_URL", FRONTEND_URL).strip()
    TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    PUBLIC_BACKEND_URL = os.getenv("PUBLIC_BACKEND_URL", BACKEND_URL).strip()
    _channel_env = os.getenv("REQUIRED_CHANNEL", "").strip()
    # REQUIRED_CHANNEL=off|none|false|0 switches the channel gate off (useful while the bot is not yet admin of the channel)
    # Optional contact e-mail for the free MyMemory translator (raises its quota from 5 000 to 50 000 characters / day)
    MYMEMORY_EMAIL = os.getenv("MYMEMORY_EMAIL", "").strip()
    DEEPL_API_KEY = os.getenv("DEEPL_API_KEY", "").strip()            # synopsis translation (free plan: 500 000 characters / month)
    GOOGLE_BOOKS_KEY = os.getenv("GOOGLE_BOOKS_KEY", "").strip()      # optional: raises the daily quota of the BD source
    # Storage: capacity of the database (Render free = 1024 MB) used for the meter / alerts, and image compression of uploaded pages.
    DB_CAPACITY_MB = _int("DB_CAPACITY_MB", 1024) or 1024
    PAGE_MAX_WIDTH = _int("PAGE_MAX_WIDTH", 1400) or 1400          # pixels; 1200 = about 60 % lighter pages than 1600
    PAGE_JPEG_QUALITY = min(95, max(40, _int("PAGE_JPEG_QUALITY", 78) or 78))
    # Uploaded chapter pages are converted to WebP (about 30 % lighter than JPEG at the same look). Default compression profile of the admin
    # upload: eco (900 px, lightest) | normal (1100 px) | hd (1400 px). The admin can still pick another one for each upload.
    # How many uploaded chapters the server converts at the same time (the others wait in line). Each conversion needs memory: 2 suits a 512 MB host.
    IMPORT_WORKERS = min(6, max(1, _int("IMPORT_WORKERS", 2) or 2))
    PAGE_PROFILE = os.getenv("PAGE_PROFILE", "normal").strip().lower() if os.getenv("PAGE_PROFILE", "normal").strip().lower() in ("eco", "normal", "hd") else "normal"
    # How often (hours) "Bientôt" titles are checked and released when complete in their language. 0 = never (button only).
    COMING_SOON_CHECK_HOURS = _int("COMING_SOON_CHECK_HOURS", 6) or 0
    CHANNEL_GATE = _channel_env.lower() not in {"off", "none", "false", "0", "no"}
    # When the gate is off the channel is still shown as a link, so keep the real name (never "@off").
    REQUIRED_CHANNEL = _channel_env if (_channel_env and CHANNEL_GATE) else REQUIRED_CHANNEL
    # Register the webhook + bot commands by itself when the server starts (production by default).
    BOT_AUTO_SETUP = _bool("BOT_AUTO_SETUP", "true" if os.getenv("APP_ENV", "development") == "production" else "false")
    TELEGRAM_INITDATA_MAX_AGE = _int("TELEGRAM_INITDATA_MAX_AGE", 86400)

    # ---- /planning du bot : sorties MangaDex de la semaine / du mois
    SCHEDULE_LANG = os.getenv("SCHEDULE_LANG", "fr").strip().lower() or "fr"                       # langue des chapitres (fr, en, es...)
    SCHEDULE_TIMEZONE = os.getenv("SCHEDULE_TIMEZONE", "Africa/Brazzaville").strip() or "Africa/Brazzaville"   # fuseau des jours / heures affichés

    # ---- parrainage et publication par les membres
    REFERRALS_REQUIRED = _int("REFERRALS_REQUIRED", 20) or 0          # personnes à inviter avant de pouvoir publier (0 = ouvert à tous)
    SUBMISSION_MAX_PAGES = _int("SUBMISSION_MAX_PAGES", 80) or 80     # pages maximum par œuvre envoyée par un membre
    SUBMISSION_MAX_PENDING = _int("SUBMISSION_MAX_PENDING", 3) or 3   # œuvres en attente de validation en même temps, par membre
    TELEGRAM_MINI_APP_SHORT_NAME = os.getenv("TELEGRAM_MINI_APP_SHORT_NAME", "").strip()   # optionnel : lien direct t.me/bot/nom?startapp=

    # ---- administrator (the owner). Identified by Telegram id, never by "id == 1".
    ADMIN_TELEGRAM_ID = _int("ADMIN_TELEGRAM_ID")
    ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "").strip()
    # Password login is OFF by default: the admin signs in through Telegram only.
    ADMIN_PASSWORD_LOGIN = _bool("ADMIN_PASSWORD_LOGIN")


_PLACEHOLDERS = ("change", "your-", "generate", "example", "secret-key")


def _weak(value):
    v = (value or "").strip().lower()
    return len(v) < 32 or any(v.startswith(p) for p in _PLACEHOLDERS)


def validate_config():
    missing = [k for k in ("SECRET_KEY", "JWT_SECRET_KEY", "DATABASE_URL") if not getattr(Config, k)]
    if missing:
        raise RuntimeError("Configuration manquante : " + ", ".join(missing))

    if Config.BACKUP_DATABASE_URL and Config.BACKUP_DATABASE_URL == Config.DATABASE_URL:
        raise RuntimeError("BACKUP_DATABASE_URL doit être une AUTRE base que DATABASE_URL")
    if Config.BACKUP_DATABASE_URL and not Config.DATABASE_URL.startswith("postgresql"):
        raise RuntimeError("La base de secours exige une base principale PostgreSQL")

    if Config.APP_ENV == "production":
        weak = [k for k in ("SECRET_KEY", "JWT_SECRET_KEY") if _weak(getattr(Config, k))]
        if weak:
            raise RuntimeError(
                "Secrets trop faibles ou encore à leur valeur d'exemple : " + ", ".join(weak)
                + ". Générez-les avec : python -c \"import secrets;print(secrets.token_urlsafe(48))\""
            )
        if not Config.TELEGRAM_BOT_TOKEN:
            raise RuntimeError("TELEGRAM_BOT_TOKEN est obligatoire en production")
        if not Config.TELEGRAM_WEBHOOK_SECRET:
            raise RuntimeError("TELEGRAM_WEBHOOK_SECRET est obligatoire en production")
        if not Config.ADMIN_TELEGRAM_ID:
            raise RuntimeError("ADMIN_TELEGRAM_ID est obligatoire en production (votre identifiant Telegram numérique)")
    return True
