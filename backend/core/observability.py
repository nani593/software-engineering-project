"""Opt-in, fail-open Langfuse observations containing metadata only."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from uuid import UUID, uuid4

from dotenv import load_dotenv

if TYPE_CHECKING:
    from langfuse import Langfuse

load_dotenv()

logger = logging.getLogger(__name__)
T = TypeVar("T")
Metadata = dict[str, str | int | float | bool]
ObservationType = Literal["span", "chain", "retriever", "embedding", "generation"]
_parent: ContextVar[Any | None] = ContextVar("langfuse_parent", default=None)


def _tracing_enabled() -> bool:
    enabled = os.getenv("LANGFUSE_TRACING_ENABLED", "").strip().lower()
    if enabled not in {"1", "true", "yes", "on"}:
        return False
    if not os.getenv("LANGFUSE_PUBLIC_KEY") or not os.getenv("LANGFUSE_SECRET_KEY"):
        logger.warning("Langfuse tracing requires both project keys.")
        return False
    return True


def _get_langfuse_client() -> Langfuse:
    from langfuse import get_client

    return get_client()


def _telemetry_failure(operation: str, exc: Exception) -> None:
    # SDK errors can contain request details or credentials. Never log their text.
    logger.warning("Langfuse %s failed (%s).", operation, type(exc).__name__)


def update_observation(observation: Any | None, **kwargs: Any) -> None:
    if observation is not None:
        try:
            observation.update(**kwargs)
        except Exception as exc:
            _telemetry_failure("update", exc)


def score_trace(observation: Any | None, name: str, value: float) -> None:
    """Attach deterministic evaluation metrics to a trace, without inputs/outputs."""
    if observation is not None:
        try:
            observation.score_trace(name=name, value=value, data_type="NUMERIC")
        except Exception as exc:
            _telemetry_failure("score", exc)


@contextmanager
def trace_span(
    name: str,
    *,
    metadata: Metadata | None = None,
    session_id: UUID | None = None,
    user_id: UUID | None = None,
    as_type: ObservationType = "span",
    model_name: str | None = None,
    model_parameters: Metadata | None = None,
) -> Iterator[Any | None]:
    """Time an operation; propagate parent observations without capturing errors.

    Manual observations do not automatically log inputs, outputs or exceptions.
    Only callers' bounded, explicitly selected metadata is exported.
    """
    if not _tracing_enabled():
        yield None
        return

    observation = None
    token = None
    scope = ExitStack()
    try:
        args: dict[str, Any] = {
            "name": name,
            "as_type": as_type,
            "metadata": metadata or {},
        }
        if model_name is not None:
            args["model"] = model_name
        if model_parameters is not None:
            args["model_parameters"] = model_parameters
        parent = _parent.get()
        if parent is None:
            from langfuse import propagate_attributes

            # Manual spans inherit attributes at creation, including the root.
            scope.enter_context(
                propagate_attributes(
                    session_id=str(session_id or uuid4()),
                    user_id=str(user_id) if user_id else None,
                )
            )
        # The SDK's child-observation API preserves OpenTelemetry sampling and
        # the actual parent. trace_context is for joining remote traces.
        starter = parent if parent is not None else _get_langfuse_client()
        observation = starter.start_observation(**args)
        token = _parent.set(observation)
    except Exception as exc:
        _telemetry_failure("start", exc)

    try:
        yield observation
    except Exception as exc:
        update_observation(
            observation, level="ERROR", status_message=type(exc).__name__
        )
        raise
    finally:
        if token is not None:
            _parent.reset(token)
        if observation is not None:
            try:
                observation.end()
            except Exception as exc:
                _telemetry_failure("end", exc)
        try:
            scope.close()
        except Exception as exc:
            _telemetry_failure("session cleanup", exc)


def invoke_generation(
    invoke: Callable[[], T],
    *,
    model_name: str,
    metadata: Metadata,
    model_parameters: Metadata | None = None,
) -> T:
    """Run a generation exactly once, preserving the provider's response/error."""
    with trace_span(
        "generate-answer",
        as_type="generation",
        model_name=model_name,
        metadata=metadata,
        model_parameters=model_parameters,
    ) as observation:
        response = invoke()
        if observation is not None:
            usage = getattr(response, "usage_metadata", None)
            if isinstance(usage, Mapping):
                input_tokens = usage.get("input_tokens")
                output_tokens = usage.get("output_tokens")
                if (
                    type(input_tokens) is int
                    and type(output_tokens) is int
                    and input_tokens >= 0
                    and output_tokens >= 0
                ):
                    update_observation(
                        observation,
                        usage_details={"input": input_tokens, "output": output_tokens},
                    )
        return response


def flush_langfuse() -> None:
    if _tracing_enabled():
        try:
            _get_langfuse_client().flush()
        except Exception as exc:
            _telemetry_failure("flush", exc)
