"""Bounded, immutable public GitHub snapshots for the hosted worker (no Git binary)."""

from __future__ import annotations

import gzip
import io
import json
import re
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from backend.ingestion.file_filter import IGNORED_DIRECTORIES, IGNORED_FILES
from backend.ingestion.github_loader import normalize_repository_url
from backend.ingestion.markdown_chunker import readme_ingestion_enabled

MAX_REPOSITORY_KB = 8 * 1024
MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024
MAX_EXPANDED_BYTES = 20 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_ARCHIVE_MEMBERS = 1500
MAX_SOURCE_FILES = 60
MAX_FILE_BYTES = 128 * 1024
MAX_SOURCE_BYTES = 768 * 1024
MAX_CODE_UNITS = 300
MAX_CHUNKS = 200
MAX_CHUNK_BYTES = 512 * 1024
DOWNLOAD_DEADLINE_SECONDS = 35

_SHA = re.compile(r"[a-f0-9]{40}")
_SAFE_PART = re.compile(r"[a-zA-Z0-9_.@+ -]{1,160}")
_RESERVED = re.compile(r"(?i)^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)")
# Recognizable credential forms only; not a comprehensive secret scanner.
_SECRET = re.compile(
    rb"(?:-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|"
    rb"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})|"
    rb"gsk_[A-Za-z0-9]{30,}|sk-(?:proj-)?[A-Za-z0-9_-]{24,}|AKIA[A-Z0-9]{16})"
)


class HostedArchiveError(ValueError):
    """Public input cannot be indexed safely under the hosted limits."""


@dataclass(frozen=True)
class HostedSnapshot:
    repository_url: str
    commit_sha: str
    directory: Path
    files: int


def _bounded_get(client: httpx.Client, url: str, limit: int, deadline: float) -> bytes:
    # URLs are built only from normalized GitHub slugs and a validated SHA.
    if time.monotonic() >= deadline:
        raise HostedArchiveError("GitHub download timed out.")
    try:
        with client.stream(
            "GET", url, headers={"Accept-Encoding": "identity"}
        ) as response:
            if response.status_code != 200:
                raise HostedArchiveError(
                    "Public GitHub repository could not be downloaded."
                )
            declared = response.headers.get("content-length")
            if declared and (not declared.isdigit() or int(declared) > limit):
                raise HostedArchiveError(
                    "Repository download exceeds the hosted size limit."
                )
            data = bytearray()
            for chunk in response.iter_raw(chunk_size=65536):
                if time.monotonic() >= deadline:
                    raise HostedArchiveError("GitHub download timed out.")
                if len(data) + len(chunk) > limit:
                    raise HostedArchiveError(
                        "Repository download exceeds the hosted size limit."
                    )
                data.extend(chunk)
            return bytes(data)
    except httpx.HTTPError as exc:
        raise HostedArchiveError("Public GitHub download failed or timed out.") from exc


def _metadata(client: httpx.Client, url: str, deadline: float):
    try:
        return json.loads(_bounded_get(client, url, MAX_METADATA_BYTES, deadline))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise HostedArchiveError(
            "GitHub returned invalid repository metadata."
        ) from exc


def _safe_parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.rstrip("/").split("/"))
    if (
        not parts
        or any(p in {"", ".", ".."} for p in parts)
        or "\\" in name
        or ":" in name
        or "\x00" in name
        or any(ord(c) < 32 for c in name)
    ):
        raise HostedArchiveError("Unsafe repository archive path.")
    return parts


def extract_hosted_archive(compressed: bytes, target: Path) -> int:
    include_readme = readme_ingestion_enabled()
    if len(compressed) > MAX_DOWNLOAD_BYTES:
        raise HostedArchiveError("Repository download exceeds the hosted size limit.")
    if target.exists() and any(target.iterdir()):
        raise HostedArchiveError("Snapshot destination must be empty.")
    target.mkdir(parents=True, exist_ok=True)
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as compressed_file:
            expanded = compressed_file.read(MAX_EXPANDED_BYTES + 1)
        if len(expanded) > MAX_EXPANDED_BYTES:
            raise HostedArchiveError(
                "Expanded repository exceeds the hosted size limit."
            )
        with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as archive:
            root_name = None
            seen: set[str] = set()
            files = 0
            total = 0
            for count, member in enumerate(archive, 1):
                if count > MAX_ARCHIVE_MEMBERS:
                    raise HostedArchiveError("Repository has too many archive entries.")
                parts = _safe_parts(member.name)
                if root_name is None:
                    root_name = parts[0]
                if parts[0] != root_name:
                    raise HostedArchiveError("Repository archive has multiple roots.")
                if len(parts) < 2 or not member.isfile():
                    continue
                relative = parts[1:]
                name = relative[-1].lower()
                if any(
                    p.lower() in IGNORED_DIRECTORIES or p.startswith(".")
                    for p in relative[:-1]
                ):
                    continue
                if (
                    name in IGNORED_FILES
                    or name.startswith(".")
                    or name in {"secrets.py", "credentials.py"}
                ):
                    continue
                if not (
                    name.endswith(".py")
                    or (include_readme and len(relative) == 1 and name == "readme.md")
                ):
                    continue
                if len("/".join(relative)) > 240 or any(
                    not _SAFE_PART.fullmatch(p)
                    or p.endswith((".", " "))
                    or _RESERVED.match(p)
                    for p in relative
                ):
                    raise HostedArchiveError("Unsupported repository source path.")
                key = "/".join(relative).casefold()
                if key in seen:
                    raise HostedArchiveError("Duplicate repository source path.")
                seen.add(key)
                if (
                    member.size > MAX_FILE_BYTES
                    or files >= MAX_SOURCE_FILES
                    or total + member.size > MAX_SOURCE_BYTES
                ):
                    raise HostedArchiveError(
                        "Repository exceeds hosted source file/byte limits."
                    )
                fileobj = archive.extractfile(member)
                if fileobj is None:
                    raise HostedArchiveError("Repository source could not be read.")
                with fileobj:
                    data = fileobj.read(MAX_FILE_BYTES + 1)
                if len(data) != member.size or len(data) > MAX_FILE_BYTES:
                    raise HostedArchiveError("Invalid archive source size.")
                if b"\x00" in data:
                    continue
                if _SECRET.search(data):
                    raise HostedArchiveError(
                        "Recognizable credential detected; indexing refused."
                    )
                path = target.joinpath(*relative)
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.resolve().is_relative_to(target.resolve()):
                    raise HostedArchiveError("Unsafe repository archive path.")
                with path.open("xb") as output:
                    output.write(data)
                files += 1
                total += len(data)
        if not files:
            raise HostedArchiveError("Repository contains no permitted source files.")
        return files
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise HostedArchiveError("Invalid repository archive.") from exc


def fetch_hosted_snapshot(
    repository_url: str, directory: Path, *, client: httpx.Client | None = None
) -> HostedSnapshot:
    url = normalize_repository_url(repository_url)
    owner, repo = url.rsplit("/", 2)[-2:]
    endpoint = f"https://api.github.com/repos/{owner}/{repo}"
    deadline = time.monotonic() + DOWNLOAD_DEADLINE_SECONDS
    owned = client is None
    if client is None:
        client = httpx.Client(
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(10, connect=5),
            headers={
                "User-Agent": "Code-Atlas-hosted-demo",
                "Accept": "application/vnd.github+json",
            },
        )
    try:
        info = _metadata(client, endpoint, deadline)
        if (
            not isinstance(info, dict)
            or info.get("private") is not False
            or info.get("disabled") is True
            or type(info.get("size")) is not int
            or not 0 <= info["size"] <= MAX_REPOSITORY_KB
        ):
            raise HostedArchiveError(
                "Only small public GitHub repositories are supported."
            )
        commits = _metadata(client, endpoint + "/commits?per_page=1", deadline)
        sha = (
            commits[0].get("sha")
            if isinstance(commits, list) and commits and isinstance(commits[0], dict)
            else None
        )
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise HostedArchiveError("GitHub repository has no valid commit snapshot.")
        archive = _bounded_get(
            client,
            f"https://codeload.github.com/{owner}/{repo}/tar.gz/{sha}",
            MAX_DOWNLOAD_BYTES,
            deadline,
        )
        files = extract_hosted_archive(archive, directory)
        return HostedSnapshot(url, sha, directory, files)
    finally:
        if owned:
            client.close()
