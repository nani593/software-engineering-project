"""Owner-run additive per-client OAuth admission migration."""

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
    """Apply and validate schema and scoped grants in caller transaction."""
    path = Path(__file__).resolve().parent / "client_oauth_limits.sql"
    connection.execute(path.read_text(encoding="utf-8"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--database", default="neondb")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.apply:
        parser.error("Review client_oauth_limits.sql and explicitly use --apply.")
    neon = shutil.which("neon.cmd") or shutil.which("neon")
    if neon is None:
        raise RuntimeError("Neon CLI must be installed and authenticated.")
    owner = connection_string(
        neon, args.project_id, args.branch, "neondb_owner", args.database
    )
    with psycopg.connect(owner, connect_timeout=15) as connection:
        apply(connection)
    print("Client OAuth admission schema and scoped grants verified.")
    print("Existing credentials and sessions unchanged.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            f"Setup stopped: {type(exc).__name__}. No credential printed.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
