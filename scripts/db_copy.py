"""Copy a PostgreSQL database into another: migration to Prisma Postgres, backup refresh, restoration after a failover.

Usage
    # 1. Migration: old database (Render...) -> Prisma Postgres
    python scripts/db_copy.py --from "postgresql://OLD..." --to "postgres://USER:PASS@db.prisma.io:5432/postgres?sslmode=require"

    # 2. Fill / refresh the backup database by hand (primary = DATABASE_URL, backup = BACKUP_DATABASE_URL)
    python scripts/db_copy.py --from primary --to backup --prune

    # 3. After a failover, once the primary is back: put what was written on the backup into the primary, then restart the service
    python scripts/db_copy.py --from backup --to primary

--from / --to accept a full address or the words "primary" (DATABASE_URL) and "backup" (BACKUP_DATABASE_URL).
--prune also deletes from the target the rows that no longer exist in the source (never applied to a table that is empty in the source).
The script asks you to type "oui" before writing; --yes skips the question.
Prefer the DIRECT Prisma address (db.prisma.io) for this script.
"""
import argparse
import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import Config, normalize_db_url  # noqa: E402
from services.dbsync import copy_database  # noqa: E402


def resolve(value):
    url = {"primary": Config.DATABASE_URL, "backup": Config.BACKUP_DATABASE_URL}.get(value, value)
    url = normalize_db_url(url)
    if not url:
        sys.exit(f"Adresse « {value} » vide : renseigne DATABASE_URL / BACKUP_DATABASE_URL ou donne l'adresse complète.")
    return url


def label(url):
    p = urlsplit(url)
    return f"{p.hostname}:{p.port or 5432}{p.path}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="source", required=True)
    ap.add_argument("--to", dest="target", required=True)
    ap.add_argument("--prune", action="store_true")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()
    source, target = resolve(args.source), resolve(args.target)
    if source == target:
        sys.exit("La source et la destination sont la même base.")
    print(f"Source      : {label(source)}\nDestination : {label(target)}\nSuppression des lignes absentes de la source : {'oui' if args.prune else 'non'}")
    if not args.yes and input('Tape "oui" pour copier : ').strip().lower() != "oui":
        sys.exit("Annulé.")
    res = copy_database(source, target, prune=args.prune)
    if "skipped" in res:
        sys.exit("Copie ignorée : " + res["skipped"])
    for name, count in res["tables"].items():
        print(f"  {name:<24} {count:>8} lignes")
    print(f"Terminé : {res['rows']} lignes copiées, {res['pruned']} supprimées, {res['seconds']} s.")


if __name__ == "__main__":
    main()
