"""Private Vercel Queues consumer for one bounded hosted indexing job."""

import asyncio
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from pydantic import UUID4, BaseModel
from vercel.queue import QueueClient, Topic, subscribe

# The Python function has no Git executable. The hosted loader uses HTTPS only.
os.environ["GIT_PYTHON_REFRESH"] = "quiet"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
from backend.ingestion.embedder import CodeEmbedder

if __package__:
    from .download_model import prepare_model
    from .hosted_jobs import indexing_enabled, process_job
else:
    from download_model import prepare_model
    from hosted_jobs import indexing_enabled, process_job


class IndexMessage(BaseModel):
    job_id: UUID4


INDEX_TOPIC = Topic[IndexMessage]("atlas-index-jobs")


async def publish_job(job_id: UUID) -> None:
    queue = QueueClient(region="iad1", timeout=15)
    await queue.send(
        INDEX_TOPIC,
        IndexMessage(job_id=job_id),
        idempotency_key=str(job_id),
        retention=timedelta(minutes=15),
    )


def run_worker(job_id: UUID) -> None:
    if not indexing_enabled():
        return
    # Use the pinned bundle when present. A separately generated queue function
    # may not have bundled build assets; the fallback checks the same SHA-256.
    bundled = Path(__file__).resolve().parent / "model"
    old_path = os.environ.get("ATLAS_ONNX_MODEL_DIR")
    with TemporaryDirectory() as temporary:

        def embedder_factory():
            model = bundled
            if not (
                (model / "model.onnx").is_file()
                and (model / "tokenizer.json").is_file()
            ):
                model = Path(temporary) / "model"
                prepare_model(Path(temporary))
            os.environ["ATLAS_ONNX_MODEL_DIR"] = str(model)
            return CodeEmbedder()

        try:
            process_job(job_id, embedder_factory=embedder_factory)
        finally:
            if old_path is None:
                os.environ.pop("ATLAS_ONNX_MODEL_DIR", None)
            else:
                os.environ["ATLAS_ONNX_MODEL_DIR"] = old_path


@subscribe(
    topic=INDEX_TOPIC,
    consumer_group="atlas-index-worker",
    max_concurrency=1,
    max_attempts=1,
)
async def handle_index(message: IndexMessage) -> None:
    await asyncio.to_thread(run_worker, message.job_id)
