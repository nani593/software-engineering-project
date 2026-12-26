"""Optional metadata-only Langfuse tracing for answer generation."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

from dotenv import load_dotenv

if TYPE_CHECKING:
    from langfuse import Langfuse

load_dotenv()

logger = logging.getLogger(__name__)
T = TypeVar("T")


class _GenerationObservation(Protocol):
    def update(
        self,
        *,
        usage_details: dict[str, int] | None = None,
        level: Literal["ERROR"] | None = None,
        status_message: str | None = None,
    ) -> object: ...

    def end(self) -> object: ...


def _tracing_enabled() -> bool:
    enabled = os.getenv("LANGFUSE_TRACING_ENABLED", "").strip().lower()
    if enabled not in {"1", "true", "yes", "on"}:
        return False

    public_key = os.getenv("LANGFUSE_PUBLIC_KEY")
    secret_key = os.getenv("LANGFUSE_SECRET_KEY")
    if not public_key or not secret_key:
        if public_key or secret_key:
            logger.warning(
                "Langfuse tracing is enabled but requires both project keys; "
                "tracing is disabled."
            )
        return False
    return True


def _get_langfuse_client() -> Langfuse:
    from langfuse import get_client

    return get_client()


def invoke_generation(
    invoke: Callable[[], T],
    *,
    model_name: str,
    metadata: dict[str, str | int],
    model_parameters: dict[str, str | int | float | bool] | None = None,
) -> T:
    """Run a generation and record only metadata and token usage."""
    if not _tracing_enabled():
        return invoke()

    observation: _GenerationObservation = _get_langfuse_client().start_observation(
        name="generate-answer",
        as_type="generation",
        model=model_name,
        metadata=metadata,
        model_parameters=model_parameters,
    )
    try:
        response = invoke()
    except Exception as exc:
        observation.update(level="ERROR", status_message=type(exc).__name__)
        raise
    else:
        usage = getattr(response, "usage_metadata", None)
        if isinstance(usage, Mapping):
            input_tokens = usage.get("input_tokens")
            output_tokens = usage.get("output_tokens")
            if (
                isinstance(input_tokens, int)
                and not isinstance(input_tokens, bool)
                and isinstance(output_tokens, int)
                and not isinstance(output_tokens, bool)
            ):
                observation.update(
                    usage_details={
                        "input": input_tokens,
                        "output": output_tokens,
                    }
                )
        return response
    finally:
        observation.end()


def flush_langfuse() -> None:
    if _tracing_enabled():
        _get_langfuse_client().flush()
