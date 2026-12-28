"""Read only the unique, unpublished READY deployment for this CD attempt."""

from __future__ import annotations

import json
import re
import sys
from typing import Any

_HOST = re.compile(r"(?:https://)?([a-z0-9][a-z0-9-]*\.vercel\.app)\Z")
_DEPLOYMENT_ID = re.compile(r"dpl_[A-Za-z0-9]+\Z")


def candidate_url(listing: Any, commit: str, release_run: str) -> str:
    """Fail closed if the listing cannot identify this exact candidate."""
    if not isinstance(listing, dict) or not isinstance(
        listing.get("deployments"), list
    ):
        raise ValueError("Unexpected deployment listing.")
    matches = [
        item
        for item in listing["deployments"]
        if isinstance(item, dict)
        and isinstance(item.get("meta"), dict)
        and item["meta"].get("atlasCommit") == commit
        and item["meta"].get("atlasReleaseRun") == release_run
    ]
    if len(matches) != 1:
        raise ValueError("Expected exactly one deployment for this release attempt.")
    candidate = matches[0]
    if (
        candidate.get("state") != "READY"
        or candidate.get("target") != "production"
        or candidate.get("current") is not False
        or not isinstance(candidate.get("id"), str)
        or not _DEPLOYMENT_ID.fullmatch(candidate["id"])
    ):
        raise ValueError("Candidate is not a ready, unpublished production deployment.")
    url = candidate.get("url")
    match = _HOST.fullmatch(url) if isinstance(url, str) else None
    if match is None:
        raise ValueError("Candidate URL is not a generated Vercel HTTPS hostname.")
    return f"https://{match[1]}"


def main() -> int:
    """Read JSON from stdin without logging its contents."""
    if len(sys.argv) != 3:
        print("Expected commit SHA and release run identifiers.", file=sys.stderr)
        return 1
    try:
        print(candidate_url(json.load(sys.stdin), sys.argv[1], sys.argv[2]))
    except (ValueError, TypeError):
        print("Exact READY candidate verification failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
