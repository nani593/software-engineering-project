"""Materialize and verify pinned model assets inside the Vercel build."""

import hashlib
import shutil
import urllib.request
from pathlib import Path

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


def prepare_model(target: Path, model_cache: Path | None = None) -> None:
    (target / "model").mkdir(exist_ok=True)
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
    prepare_model(Path(__file__).resolve().parent)
