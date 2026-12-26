
import os
import re
import subprocess
from pathlib import Path

from git import Repo
from git.exc import GitCommandError

REPOSITORY_DIR = Path("data/repositories")
CLONE_TIMEOUT_SECONDS = 120
WINDOWS_TASKKILL_TIMEOUT_SECONDS = 10
WINDOWS_PROCESS_WAIT_TIMEOUT_SECONDS = 5


class CloneError(RuntimeError):
    """Git could not fetch the requested repository."""


def _terminate_windows_process_tree(process: subprocess.Popen) -> None:
    cleanup_error: Exception | None = None
    try:
        result = subprocess.run(
            ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=WINDOWS_TASKKILL_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        cleanup_error = exc
    else:
        if result.returncode != 0:
            cleanup_error = RuntimeError("taskkill failed")

    try:
        process.wait(timeout=WINDOWS_PROCESS_WAIT_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if cleanup_error is None:
            cleanup_error = exc
        try:
            process.kill()
        except OSError as kill_error:
            if cleanup_error is None:
                cleanup_error = kill_error
        try:
            process.wait(timeout=WINDOWS_PROCESS_WAIT_TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as wait_error:
            if cleanup_error is None:
                cleanup_error = wait_error
    finally:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError as exc:
                    if cleanup_error is None:
                        cleanup_error = exc

    if cleanup_error is not None:
        raise CloneError(
            "Unable to terminate timed-out Git process tree"
        ) from cleanup_error


def _clone_with_windows_timeout(
    repository_url: str,
    destination: Path,
    *,
    env: dict[str, str],
    timeout: int,
) -> None:
    command = [
        Repo.GitCommandWrapperType.GIT_PYTHON_GIT_EXECUTABLE,
        "clone",
        "--depth=1",
        "--",
        repository_url,
        str(destination),
    ]
    process_env = os.environ.copy()
    process_env.update(env)
    process = subprocess.Popen(
        command,
        env=process_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    try:
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_windows_process_tree(process)
        raise

    if return_code:
        raise GitCommandError(command, return_code)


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

    env = {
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
    }

    try:
        if os.name == "nt":
            _clone_with_windows_timeout(
                repository_url,
                destination,
                env=env,
                timeout=CLONE_TIMEOUT_SECONDS,
            )
        else:
            Repo.clone_from(
                repository_url,
                destination,
                depth=1,
                kill_after_timeout=CLONE_TIMEOUT_SECONDS,
                env=env,
            )
    except GitCommandError as exc:
        raise CloneError(
            "Repository cloning failed"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise CloneError("Repository cloning timed out") from exc
    except OSError as exc:
        raise CloneError("Repository cloning failed") from exc

    return str(destination.resolve())
