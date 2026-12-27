"""Owner-run preparation for scoped hosted OAuth sessions and search quotas.

Run only after reviewing the SQL; credentials are neither printed nor deployed.
"""

from __future__ import annotations

import argparse
import secrets
import shutil
import sys
from pathlib import Path

import psycopg
from psycopg import sql

if __package__:
    from .setup_indexer import connection_string
else:
    from setup_indexer import connection_string


def apply(connection: psycopg.Connection) -> None:
    """Apply both SQL files in the caller's transaction, never reset a role."""
    exists = connection.execute(
        "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'atlas_auth'"
    ).fetchone()
    if not exists:
        connection.execute(
            sql.SQL(
                "CREATE ROLE atlas_auth LOGIN NOINHERIT PASSWORD {} CONNECTION LIMIT 5"
            ).format(sql.Literal(secrets.token_urlsafe(32)))
        )
    base = Path(__file__).resolve().parent
    connection.execute((base / "search_quota.sql").read_text(encoding="utf-8"))
    connection.execute((base / "auth_schema.sql").read_text(encoding="utf-8"))
    result = connection.execute(
        """SELECT
             has_function_privilege('atlas_preview','atlas_hosted.reserve_search(bigint)','EXECUTE'),
             has_table_privilege('atlas_auth','atlas_auth_data.sessions','SELECT'),
             has_table_privilege('atlas_auth','atlas_auth_data.sessions','INSERT'),
             has_table_privilege('atlas_auth','atlas_auth_data.sessions','DELETE'),
             has_table_privilege('atlas_preview','atlas_auth_data.sessions','SELECT'),
             has_table_privilege('atlas_indexer','atlas_auth_data.sessions','SELECT'),
             has_table_privilege('atlas_auth','public.repositories','SELECT')"""
    ).fetchone()
    if result != (True, True, True, True, False, False, False):
        raise RuntimeError("Unexpected authentication or search grants.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--database", default="neondb")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.apply:
        parser.error("Review auth_schema.sql and search_quota.sql; then use --apply.")
    neon = shutil.which("neon.cmd") or shutil.which("neon")
    if neon is None:
        raise RuntimeError("Neon CLI must be installed and authenticated.")
    owner = connection_string(
        neon, args.project_id, args.branch, "neondb_owner", args.database
    )
    with psycopg.connect(owner, connect_timeout=15) as connection:
        apply(connection)
    print("Authentication schema and search quotas verified.")
    print("Reset atlas_auth's password in Neon Console and configure its DSN yourself.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            f"Setup stopped: {type(exc).__name__}. No credential printed.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
