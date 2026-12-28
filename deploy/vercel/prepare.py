"""Produce an isolated deploy directory, excluding local secrets and git metadata."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(__file__).resolve().parent
if __package__:
    from .download_model import prepare_model
else:
    from download_model import prepare_model


def _copy_runtime(source: Path, output: Path, allowed_root: Path) -> None:
    if (
        source.is_symlink()
        or not source.is_file()
        or not source.resolve().is_relative_to(allowed_root.resolve())
    ):
        raise ValueError(f"Unsafe staging input: {source.name}")
    shutil.copyfile(source, output)


def prepare(
    target: Path, model_cache: Path | None = None, *, defer_model_download: bool = False
) -> None:
    # Refuse nonempty output paths, avoiding overwriting any local project.
    target.mkdir(parents=True, exist_ok=True)
    if any(target.iterdir()):
        raise ValueError("Deployment output directory must be empty.")
    for source in (ROOT / "backend").rglob("*.py"):
        if source.name.startswith("test_") or source.name == "conftest.py":
            continue
        output = target / source.relative_to(ROOT)
        output.parent.mkdir(parents=True, exist_ok=True)
        _copy_runtime(source, output, ROOT)
    # Stage only runtime assets; browser tests, local files and future secrets
    # must not become deployable merely because they sit under frontend/.
    public = target / "frontend" / "public"
    public.mkdir(parents=True, exist_ok=True)
    for name in ("atlas.svg", "client.js", "style.css"):
        _copy_runtime(ROOT / "frontend" / "public" / name, public / name, ROOT)
    for name in (
        "app.py",
        "hosted_ask.py",
        "hosted_access_requests.py",
        "hosted_auth.py",
        "hosted_github_oauth.py",
        "hosted_role_policy.py",
        "hosted_search_policy.py",
        "hosted_session_store.py",
        "hosted_jobs.py",
        "hosted_worker.py",
        "download_model.py",
        "requirements.txt",
        "vercel.json",
        ".vercelignore",
        ".python-version",
    ):
        _copy_runtime(CONFIG / name, target / name, CONFIG)
    dependencies = (
        (CONFIG / "requirements.txt").read_text(encoding="utf-8").splitlines()
    )
    (target / "pyproject.toml").write_text(
        '[project]\nname = "code-atlas-hosted"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12,<3.13"\n'
        + "dependencies = [\n"
        + "".join(
            f"  {json.dumps(dependency)},\n"
            for dependency in dependencies
            if dependency.strip()
        )
        + ']\n\n[[tool.vercel.subscribers]]\nentrypoint = "hosted_worker"\n',
        encoding="utf-8",
    )
    _copy_runtime(CONFIG / "index.html", target / "frontend/index.html", CONFIG)
    _copy_runtime(CONFIG / "app.js", target / "frontend/public/app.js", CONFIG)
    if not defer_model_download:
        prepare_model(target, model_cache)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model-cache", type=Path)
    parser.add_argument("--defer-model-download", action="store_true")
    args = parser.parse_args()
    prepare(
        args.output, args.model_cache, defer_model_download=args.defer_model_download
    )
