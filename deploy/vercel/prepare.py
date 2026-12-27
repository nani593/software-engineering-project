"""Produce an isolated deploy directory, excluding local secrets and git metadata."""

from __future__ import annotations

import argparse
import hashlib
import shutil
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = Path(__file__).resolve().parent
REVISION = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
MODEL_ROOT = f"https://huggingface.co/BAAI/bge-small-en-v1.5/resolve/{REVISION}/"
ASSETS = {
    "onnx/model.onnx": (
        "828e1496d7fabb79cfa4dcd84fa38625c0d3d21da474a00f08db0f559940cf35"
    ),
    "tokenizer.json": (
        "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66"
    ),
}


def hash_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def prepare(target: Path, model_cache: Path | None = None) -> None:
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
        "requirements.txt",
        "vercel.json",
        ".vercelignore",
        ".python-version",
    ):
        shutil.copyfile(CONFIG / name, target / name)
    shutil.copyfile(CONFIG / "index.html", target / "frontend/index.html")
    shutil.copyfile(CONFIG / "app.js", target / "frontend/public/app.js")
    (target / "model").mkdir()
    for name, checksum in ASSETS.items():
        filename = Path(name).name
        out = target / "model" / filename
        if model_cache is not None:
            shutil.copyfile(model_cache / filename, out)
        else:
            with (
                urllib.request.urlopen(MODEL_ROOT + name, timeout=120) as response,
                out.open("wb") as file,
            ):
                shutil.copyfileobj(response, file)
        if hash_file(out) != checksum:
            raise ValueError(f"Model asset checksum mismatch: {filename}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--model-cache", type=Path)
    args = parser.parse_args()
    prepare(args.output, args.model_cache)
