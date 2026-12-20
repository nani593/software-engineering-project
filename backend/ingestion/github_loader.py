
import re
from pathlib import Path

from git import Repo
from git.exc import GitCommandError


REPOSITORY_DIR = Path("data/repositories")


def clone_repository(repository_url: str) -> str:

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

    repo_name = repo_name.removesuffix(".git")

    if not repo_name:
        raise ValueError("Invalid repository name")

    REPOSITORY_DIR.mkdir(parents=True, exist_ok=True)

    destination = REPOSITORY_DIR / f"{owner}_{repo_name}"

    if destination.exists():
        raise FileExistsError(
            f"Repository already exists: {destination}"
        )

    try:
        Repo.clone_from(
            repository_url,
            destination,
            depth=1
        )

    except GitCommandError as exc:
        raise RuntimeError(
            f"Repository cloning failed: {exc}"
        ) from exc

    return str(destination.resolve())
