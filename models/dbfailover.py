"""Manga Gallery FR - automatic failover: primary database (Prisma Postgres) -> backup database.

Plugged into SQLAlchemy as the pool's `creator` (see main.py), so it only decides WHERE a new connection is opened:

    1. normal case: every new connection goes to DATABASE_URL (the primary);
    2. if the primary refuses DB_FAILOVER_TRIES connection attempts in a row, this worker switches to BACKUP_DATABASE_URL
       and stays there until the service restarts (no flapping between two databases that no longer hold the same data);
    3. pooled connections that were open on the dead primary are detected by pool_pre_ping and re-opened on the backup.

While the backup is active, whatever members write (reading progress, favorites, comments...) is written to the BACKUP.
When the primary is back, copy those changes to it BEFORE restarting:
    python scripts/db_copy.py --from backup --to primary
The periodic backup copy (services/dbsync.py) only runs while the primary is the active database, so it can never overwrite
the backup with older data.
"""
import logging
import threading
import time

from config import Config

log = logging.getLogger("mgfr.db")

CONNECT_TIMEOUT = 8
RETRY_DELAY = 1.5
_state = {"active": "primary", "since": None, "reason": None}
_lock = threading.Lock()


def _conninfo(url):
    """SQLAlchemy address -> libpq address understood by psycopg."""
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def _open(url):
    import psycopg
    # prepare_threshold=None: no server-side prepared statements (a pooler such as pooled.db.prisma.io does not support them)
    return psycopg.connect(_conninfo(url), connect_timeout=CONNECT_TIMEOUT, prepare_threshold=None)


def active():
    """"primary" or "backup" (for this worker)."""
    return _state["active"]


def status():
    return {"active": _state["active"], "since": _state["since"], "reason": _state["reason"],
            "backup_configured": bool(Config.BACKUP_DATABASE_URL), "failover_tries": Config.DB_FAILOVER_TRIES}


def connect():
    """Pool `creator`: returns a new psycopg connection to the primary, or to the backup when the primary is down."""
    backup = Config.BACKUP_DATABASE_URL
    if _state["active"] == "backup":
        return _open(backup)
    last = None
    for attempt in range(Config.DB_FAILOVER_TRIES):
        try:
            return _open(Config.DATABASE_URL)
        except Exception as exc:                       # network down, database stopped, quota exceeded, wrong password...
            last = exc
            if attempt < Config.DB_FAILOVER_TRIES - 1:
                time.sleep(RETRY_DELAY)
    if not backup:
        raise last
    try:
        conn = _open(backup)
    except Exception:
        log.error("Primary AND backup databases are unreachable")
        raise last
    with _lock:
        if _state["active"] != "backup":
            _state.update(active="backup", since=time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
                          reason=str(last).splitlines()[0][:200] if str(last) else type(last).__name__)
            log.error("FAILOVER: primary database unreachable (%s). Now serving from the BACKUP database. "
                      "When the primary is back run `python scripts/db_copy.py --from backup --to primary`, then restart the service.",
                      _state["reason"])
    return conn
