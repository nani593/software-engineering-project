"""Owner-run setup for a dedicated, scoped hosted indexing login.

Run explicitly in your own terminal; does not configure any Vercel secret.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[2]


def connection_string(
    neon: str, project: str, branch: str, role: str, database: str
) -> str:
    result = subprocess.run(
        [
            neon,
            "connection-string",
            branch,
            "--project-id",
            project,
            "--role-name",
            role,
            "--database-name",
            database,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    urls = [
        line.strip()
        for line in result.stdout.splitlines()
        if line.startswith("postgresql://")
    ]
    if result.returncode or len(urls) != 1:
        raise RuntimeError(
            "Neon connection string unavailable. Sign in to Neon CLI first."
        )
    return urls[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--database", default="neondb")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Explicitly permit additive migration and restricted role creation.",
    )
    args = parser.parse_args()
    if not args.apply:
        parser.error(
            "Review the migration and index_jobs.sql, then supply --apply when ready."
        )
    neon = shutil.which("neon.cmd") or shutil.which("neon")
    if not neon:
        raise RuntimeError("Neon CLI is not installed or not on PATH.")
    owner = connection_string(
        neon, args.project_id, args.branch, "neondb_owner", args.database
    )
    env = dict(os.environ)
    env["DATABASE_URL"] = owner.replace("postgresql://", "postgresql+psycopg://", 1)
    migration = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if migration.returncode:
        raise RuntimeError("Alembic migration failed. No indexing role was created.")
    print("Snapshot SHA migration applied.")
    with psycopg.connect(owner, connect_timeout=15) as connection:
        current = connection.execute(
            "SELECT rolsuper,rolcreatedb,rolcreaterole FROM pg_roles "
            "WHERE rolname='atlas_indexer'"
        ).fetchone()
        if current is None:
            connection.execute(
                sql.SQL(
                    "CREATE ROLE atlas_indexer LOGIN PASSWORD {} CONNECTION LIMIT 5"
                ).format(sql.Literal(secrets.token_urlsafe(32)))
            )
        elif current != (False, False, False):
            raise RuntimeError(
                "Existing indexing role has elevated privileges; refusing to continue."
            )
        connection.execute(
            (Path(__file__).parent / "index_jobs.sql").read_text(encoding="utf-8")
        )
        connection.execute("ALTER ROLE atlas_indexer SET statement_timeout='25s'")
        connection.execute("ALTER ROLE atlas_indexer SET lock_timeout='5s'")
        rights = connection.execute(
            """SELECT has_table_privilege('atlas_indexer','repositories','INSERT'),
            has_table_privilege('atlas_indexer','repositories','UPDATE'),
            has_table_privilege('atlas_indexer','repositories','DELETE'),
            has_table_privilege('atlas_indexer','code_chunks','INSERT'),
            has_table_privilege('atlas_indexer','code_chunks','DELETE'),
            has_table_privilege('atlas_indexer','atlas_hosted.index_jobs','INSERT'),
            has_table_privilege('atlas_preview','repositories','INSERT'),
            has_table_privilege('atlas_preview','atlas_hosted.index_jobs','SELECT')"""
        ).fetchone()
        if rights != (True, True, False, True, True, True, False, False):
            raise RuntimeError(
                "Unexpected role permissions; rolling back role and grants."
            )
    print(
        "Restricted indexing role and job table ready. "
        "No credentials printed or sent to Vercel."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            f"Setup stopped: {type(exc).__name__}. "
            "Check your project and CLI authentication.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
