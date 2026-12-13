"""Manga Gallery FR - copy one PostgreSQL database into another (same tables, same models).

Three uses, one engine:
    * migration         old database -> Prisma Postgres               (scripts/db_copy.py)
    * backup            primary -> backup, every DB_SYNC_HOURS         (loop in main.py, or the admin button)
    * restoration       backup -> primary, after a failover            (scripts/db_copy.py --from backup --to primary)

How a copy works
    - tables / missing columns are created on the target first;
    - tables are copied parents first (foreign keys), in chunks, as an upsert on the primary key: rows that exist are updated, new rows
      are added. Tables holding binary files (uploaded pages, covers) are insert-only: those files never change, so they are not re-sent;
    - the source is read in ONE consistent snapshot (REPEATABLE READ);
    - optionally (prune=True) rows that no longer exist in the source are deleted from the target. A table that is empty in the source is
      never pruned (an empty read must never wipe a database);
    - auto-increment counters of the target are realigned, so new rows never collide with copied ones;
    - one copy at a time: a lock on the target database makes a second copy skip itself.
"""
import logging
import threading
import time

from sqlalchemy import Integer, LargeBinary, create_engine, inspect, select, text, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

import models  # noqa: F401  (registers every table in db.metadata)
from config import Config, engine_options, normalize_db_url
from database import db

log = logging.getLogger("mgfr.dbsync")

CHUNK = 500
BLOB_CHUNK = 10
LOCK_KEY = 727001
LAST = {"running": False, "started_at": None, "finished_at": None, "ok": None, "error": None, "rows": 0, "pruned": 0, "seconds": None}
_run_lock = threading.Lock()


def make_engine(url):
    url = normalize_db_url(url)
    if not url.startswith("postgresql"):
        raise ValueError("Seules des bases PostgreSQL sont acceptées")
    opts = engine_options(url)
    opts.update(pool_size=3, max_overflow=0)
    return create_engine(url, **opts)


def ensure_schema(engine):
    """Create the missing tables, then add the missing columns (nullable: the copy fills them)."""
    db.metadata.create_all(engine)
    insp = inspect(engine)
    for table in db.metadata.sorted_tables:
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in have:
                ddl = col.type.compile(dialect=engine.dialect)
                with engine.begin() as conn:
                    conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN IF NOT EXISTS "{col.name}" {ddl}'))
                log.warning("Target schema: added column %s.%s", table.name, col.name)


def _copy_table(src, dst, table):
    pk = list(table.primary_key.columns)
    if not pk:
        log.warning("Table %s has no primary key: skipped", table.name)
        return 0
    has_blob = any(isinstance(c.type, LargeBinary) for c in table.columns)
    non_pk = [c for c in table.columns if not c.primary_key]
    size = BLOB_CHUNK if has_blob else CHUNK
    result = src.execute(table.select().order_by(*pk).execution_options(stream_results=True, max_row_buffer=size))
    count = 0
    for part in result.partitions(size):
        rows = [dict(r._mapping) for r in part]
        stmt = pg_insert(table)
        if has_blob or not non_pk:
            stmt = stmt.on_conflict_do_nothing(index_elements=pk)
        else:
            stmt = stmt.on_conflict_do_update(index_elements=pk, set_={c.key: stmt.excluded[c.key] for c in non_pk})
        dst.execute(stmt, rows)
        count += len(rows)
    return count


def _prune_table(src, dst, table):
    pk = list(table.primary_key.columns)
    if not pk:
        return 0
    src_keys = {tuple(r) for r in src.execute(select(*pk))}
    if not src_keys:                                   # empty source: never wipe the target because of an empty read
        return 0
    extra = [k for k in (tuple(r) for r in dst.execute(select(*pk))) if k not in src_keys]
    for i in range(0, len(extra), 500):
        batch = extra[i:i + 500]
        cond = pk[0].in_([k[0] for k in batch]) if len(pk) == 1 else tuple_(*pk).in_(batch)
        dst.execute(table.delete().where(cond))
    return len(extra)


def _realign_sequences(dst):
    for table in db.metadata.sorted_tables:
        pk = list(table.primary_key.columns)
        if len(pk) == 1 and isinstance(pk[0].type, Integer) and pk[0].autoincrement in (True, "auto"):
            t, c = table.name, pk[0].name
            dst.execute(text(f'SELECT setval(pg_get_serial_sequence(\'"{t}"\', \'{c}\'), '
                             f'COALESCE((SELECT MAX("{c}") FROM "{t}"), 1), (SELECT MAX("{c}") FROM "{t}") IS NOT NULL)'))


def copy_database(source_url, target_url, prune=False):
    """Copy source -> target. Returns {"rows", "pruned", "tables": {name: rows}, "seconds"}; {"skipped": reason} if another copy is running."""
    started = time.time()
    src_engine, dst_engine = make_engine(source_url), make_engine(target_url)
    lock_conn = None
    try:
        ensure_schema(dst_engine)
        lock_conn = dst_engine.connect()
        lock_tx = lock_conn.begin()
        if not lock_conn.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": LOCK_KEY}).scalar():
            return {"skipped": "une autre copie est déjà en cours"}
        tables, pruned, total = {}, 0, 0
        with src_engine.connect().execution_options(isolation_level="REPEATABLE READ") as src:
            for table in db.metadata.sorted_tables:
                with dst_engine.begin() as dst:
                    tables[table.name] = _copy_table(src, dst, table)
                total += tables[table.name]
            if prune:
                for table in reversed(db.metadata.sorted_tables):          # children first
                    try:
                        with dst_engine.begin() as dst:
                            pruned += _prune_table(src, dst, table)
                    except Exception as exc:
                        log.warning("Prune skipped for %s: %s", table.name, str(exc).splitlines()[0][:160])
            src.rollback()
        with dst_engine.begin() as dst:
            _realign_sequences(dst)
        lock_tx.rollback()
        return {"rows": total, "pruned": pruned, "tables": tables, "seconds": round(time.time() - started, 1)}
    finally:
        if lock_conn is not None:
            lock_conn.close()
        src_engine.dispose()
        dst_engine.dispose()


def sync_to_backup(prune=True):
    """Primary -> backup. Refused while the backup is the active database (it would overwrite newer data with older data)."""
    import dbfailover
    if not Config.BACKUP_DATABASE_URL:
        return {"skipped": "aucune base de secours configurée (BACKUP_DATABASE_URL)"}
    if dbfailover.active() == "backup":
        return {"skipped": "la base de secours est la base active : copie vers elle interdite"}
    if not _run_lock.acquire(blocking=False):
        return {"skipped": "une copie est déjà en cours"}
    LAST.update(running=True, started_at=time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()), error=None)
    try:
        res = copy_database(Config.DATABASE_URL, Config.BACKUP_DATABASE_URL, prune=prune)
        if "skipped" in res:
            LAST.update(ok=None, error=res["skipped"])
        else:
            LAST.update(ok=True, rows=res["rows"], pruned=res["pruned"], seconds=res["seconds"])
            log.info("Backup database synced: %s rows, %s pruned, %ss", res["rows"], res["pruned"], res["seconds"])
        return res
    except Exception as exc:
        LAST.update(ok=False, error=str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__)
        log.exception("Backup sync failed")
        return {"error": LAST["error"]}
    finally:
        LAST.update(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()))
        _run_lock.release()
