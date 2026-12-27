"""Produce an isolated deploy directory, excluding local secrets and git metadata."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(__file__).resolve().parent
if __package__:
    from .download_model import prepare_model
else:
    from download_model import prepare_model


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
        shutil.copyfile(source, output)
    shutil.copytree(ROOT / "frontend", target / "frontend")
    for name in (
        "app.py",
        "hosted_ask.py",
        "download_model.py",
        "requirements.txt",
        "vercel.json",
        ".vercelignore",
        ".python-version",
    ):
        shutil.copyfile(CONFIG / name, target / name)
    shutil.copyfile(CONFIG / "index.html", target / "frontend/index.html")
    shutil.copyfile(CONFIG / "app.js", target / "frontend/public/app.js")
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
