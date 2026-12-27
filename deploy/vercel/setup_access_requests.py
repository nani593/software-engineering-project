"""Owner-run additive viewer access request setup; no credential changes."""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

import psycopg

if __package__:
    from .setup_indexer import connection_string
else:
    from setup_indexer import connection_string


def apply(connection: psycopg.Connection) -> None:
    """Apply and verify the additive migration in the caller's transaction."""
    path = Path(__file__).resolve().parent / "access_requests.sql"
    connection.execute(path.read_text(encoding="utf-8"))
    result = connection.execute(
        """SELECT
           has_table_privilege('atlas_auth', 'atlas_auth_data.viewer_access_requests',
              'SELECT'),
           has_table_privilege('atlas_auth', 'atlas_auth_data.viewer_access_requests',
              'INSERT'),
           has_table_privilege('atlas_auth', 'atlas_auth_data.viewer_access_requests',
              'UPDATE'),
           has_table_privilege('atlas_auth', 'atlas_auth_data.viewer_access_requests',
              'DELETE'),
           has_sequence_privilege('atlas_auth',
              'atlas_auth_data.viewer_access_revision_seq', 'USAGE'),
           has_function_privilege('atlas_auth',
              'atlas_auth_data.reserve_access_quota(text)', 'EXECUTE'),
           has_table_privilege('atlas_auth', 'atlas_auth_data.viewer_access_quota',
              'SELECT, INSERT, UPDATE, DELETE'),
           has_table_privilege('atlas_preview',
              'atlas_auth_data.viewer_access_requests',
              'SELECT, INSERT, UPDATE, DELETE'),
           has_table_privilege('atlas_indexer',
              'atlas_auth_data.viewer_access_requests',
              'SELECT, INSERT, UPDATE, DELETE'),
           has_table_privilege('atlas_auth', 'public.repositories', 'SELECT'),
           has_table_privilege('atlas_auth', 'public.code_chunks', 'SELECT'),
           has_table_privilege('atlas_auth', 'atlas_auth_data.sessions', 'UPDATE')"""
    ).fetchone()
    if result != (
        True,
        True,
        True,
        True,
        True,
        True,
        False,
        False,
        False,
        False,
        False,
        False,
    ):
        raise RuntimeError("Unexpected viewer access request grants.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--database", default="neondb")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.apply:
        parser.error("Review access_requests.sql, then explicitly use --apply.")
    neon = shutil.which("neon.cmd") or shutil.which("neon")
    if neon is None:
        raise RuntimeError("Neon CLI must be installed and authenticated.")
    owner = connection_string(
        neon, args.project_id, args.branch, "neondb_owner", args.database
    )
    with psycopg.connect(owner, connect_timeout=15) as connection:
        apply(connection)
    print("Viewer access request schema and scoped grants verified.")
    print("Existing credentials unchanged. Keep feature disabled until smoke-tested.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            f"Setup stopped: {type(exc).__name__}. No credential printed.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
