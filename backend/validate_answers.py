"""Exercise the configured chat provider using only synthetic examples."""

import json
from time import perf_counter
from uuid import UUID

from groq import APIError, APITimeoutError, RateLimitError
from langchain_core.language_models import BaseChatModel

from backend.answer import NO_EVIDENCE, InvalidModelResponseError, generate_answer
from backend.core.llm import get_llm
from backend.search import SearchHit


def _example(name: str, value: int) -> SearchHit:
    path = f"{name}.py"
    return SearchHit(
        UUID(int=1),
        f"{path}:1-2",
        path,
        1,
        2,
        name,
        None,
        "function",
        f"def {name}():\n    return {value}",
        0.01,
    )


def validate_answers(model: BaseChatModel) -> list[dict]:
    """Check a known answer, its exact source, and an unanswerable question."""
    hits = [_example("batch_size", 17), _example("retry_limit", 43)]
    cases = [
        ("supported", "What does retry_limit() return? Use only digits as claim text."),
        ("unsupported", "What is the database connection timeout in seconds?"),
    ]
    results = []
    for case, question in cases:
        started = perf_counter()
        try:
            answer = generate_answer(question, hits, llm=model)
        except RateLimitError:
            status = "rate_limited"
        except (TimeoutError, APITimeoutError):
            status = "timeout"
        except APIError:
            status = "provider_error"
        except InvalidModelResponseError:
            status = "invalid_response"
        else:
            if case == "supported":
                passed = answer.text == "43 [1]" and answer.sources == (hits[1],)
            else:
                passed = answer.text == NO_EVIDENCE and not answer.sources
            status = "passed" if passed else "failed"
        results.append(
            {
                "case": case,
                "status": status,
                "generation_ms": round((perf_counter() - started) * 1000, 2),
            }
        )
        if status in {"rate_limited", "provider_error", "timeout"}:
            break
    return results


if __name__ == "__main__":
    report = validate_answers(get_llm())
    print(json.dumps(report, indent=2))
    raise SystemExit(int(any(row["status"] != "passed" for row in report)))
