
import os
import re
from pathlib import Path

from git import Repo
from git.exc import GitCommandError

REPOSITORY_DIR = Path("data/repositories")


class CloneError(RuntimeError):
    """Git could not fetch the requested repository."""


def normalize_repository_url(repository_url: str) -> str:

    # Accept public GitHub HTTPS URLs only
    pattern = (
        r"^https://github\.com/"
        r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)"
        r"/?$"
    )

    match = re.fullmatch(pattern, repository_url.strip())

    if not match:
        raise ValueError("Invalid GitHub repository URL")

    owner, repo_name = match.groups()

    repo_name = repo_name.lower().removesuffix(".git")

    if (
        owner in {".", ".."}
        or repo_name in {"", ".", ".."}
        or repo_name.endswith(".git")
    ):
        raise ValueError("Invalid repository name")

    return f"https://github.com/{owner}/{repo_name}".lower()


def clone_repository(repository_url: str, *, directory: Path = REPOSITORY_DIR) -> str:
    repository_url = normalize_repository_url(repository_url)
    owner, repo_name = repository_url.split("/")[-2:]
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{owner}_{repo_name}"

    if destination.exists():
        raise FileExistsError(
            f"Repository already exists: {destination}"
        )

    try:
        Repo.clone_from(
            repository_url,
            destination,
            depth=1,
            kill_after_timeout=120,
            # Public indexing must not wait for an interactive login or use
            # the developer's configured Git credential helper.
            env={
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ASKPASS": "",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_COUNT": "3",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": "",
                "GIT_CONFIG_KEY_1": "http.followRedirects",
                "GIT_CONFIG_VALUE_1": "false",
                "GIT_CONFIG_KEY_2": "protocol.allow",
                "GIT_CONFIG_VALUE_2": "never",
                "GIT_ALLOW_PROTOCOL": "https",
            },
        )

    except GitCommandError as exc:
        raise CloneError(
            "Repository cloning failed"
        ) from exc

    return str(destination.resolve())
