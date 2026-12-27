"""Repository-scoped search for evaluation, answer generation and API callers."""

import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import quote
from uuid import UUID

from sqlalchemy.orm import sessionmaker

from backend.core.observability import trace_span, update_observation
from backend.ingestion.embedder import CodeEmbedder
from backend.ingestion.github_loader import normalize_repository_url
from backend.ingestion.markdown_chunker import MAX_README_CHUNKS
from backend.storage.retrieval import search_hybrid_code_chunks


@dataclass(frozen=True)
class SearchHit:
    repository_id: UUID
    chunk_id: str
    file_path: str
    start_line: int
    end_line: int
    name: str | None
    parent_name: str | None
    chunk_type: str
    content: str
    score: float
    source_url: str | None = None


# Informal overview requests need documentation-first routing, including the
# observed "tellme about this project" spelling. Keep explicit code requests
# and README comparison handling above the generic setup decision.
_OVERVIEW_REQUEST = re.compile(
    r"\b(?:tell\s*me\s+about|explain|describe)\s+(?:this|the)\s+"
    r"(?:project|repo(?:sitory)?|package|library)\b",
    re.I,
)


def _query_intent(query: str) -> str:
    """Resolve explicit source requests before broad setup vocabulary."""
    mentions_readme = re.search(r"\breadme\b", query, re.I)
    comparison = re.search(
        r"\b(compare\w*|versus|vs|conflict\w*|differ\w*|match\w*|agree\w*|"
        r"consistent|contradict\w*|behav\w*|actually|claims?)\b",
        query,
        re.I,
    )
    symbol = re.search(r"\.py\b|\w+\(|\b\w+_\w+\b", query)
    if mentions_readme:
        if comparison or re.search(
            r"\b(and|against)\s+(?:the )?(code|implementation)\b", query, re.I
        ):
            return "mixed"
        if re.search(
            r"\b(according to|say\w*|describe\w*|document\w*|recommend\w*)\b",
            query,
            re.I,
        ):
            return "readme"
        return "mixed" if symbol else "readme"

    if re.search(
        r"\b(validat\w*|enforc\w*|reject\w*|rais\w*|return\w*|internally)\b",
        query,
        re.I,
    ):
        return "code"
    if not _OVERVIEW_REQUEST.search(query) and not re.search(
        r"\b(install\w*|setup|set up|quick ?start|get(?:ting)? started|prerequisites?|"
        r"usage|overview|purpose|deploy\w*|configure|configuration|docker|"
        r"api[ _]key|verify indexing|run (?:the )?tests|requirements|"
        r"environment variables?|how to (?:run|use|start|build)|"
        r"how (?:do|can|should) (?:i|we) (?:run|use|start|enable|build|launch)|"
        r"what (?:is|does) (?:this|the) (?:project|repo(?:sitory)?|package|library))\b",
        query,
        re.I,
    ):
        return "code"
    if symbol or re.search(r"\b(implement\w*|function|method|class)\b", query, re.I):
        return "mixed"
    return "setup"


def _documentation_slots(query: str, top_k: int) -> int:
    intent = _query_intent(query)
    if intent == "mixed":
        return min(2, top_k // 2)
    if intent == "readme":
        return top_k
    return min(3, top_k) if intent == "setup" else 0


def _rank_docs(docs, query):
    """Break up broad vector matches using the introduction or full term coverage."""
    if _OVERVIEW_REQUEST.search(query) or re.search(
        r"\b(?:project overview|overview|purpose|what does (?:this|the) "
        r"(?:project|repo(?:sitory)?|package|library) do|what is this project)\b",
        query,
        re.I,
    ):
        first = min(docs, key=lambda pair: pair[0].start_line)
        return [first] + [pair for pair in docs if pair is not first]

    def words(text):
        return set(re.findall(r"[^\W_]{3,}", text.casefold()))

    if re.search(r"\bget(?:ting)? started\b", query, re.I):
        docs = sorted(
            docs,
            key=lambda pair: (
                not re.search(
                    r"\b(getting started|quick ?start|installation|setup)\b",
                    pair[0].name or "",
                    re.I,
                )
            ),
        )
    # A README question names the source, not necessarily the section.
    topic = re.sub(
        r"^.*?\breadme(?:\.md)?\s+(?:say|tell us|explain)\s+about\s+",
        "",
        query,
        flags=re.I,
    )
    terms = words(topic) - set(
        "the how what can use does this that for with without from and".split()
    )

    def priority(pair):
        chunk = pair[0]
        heading = words(chunk.name or "")
        matches = heading | words(chunk.content)
        return (terms <= matches, len(heading & terms))

    # Stable sort preserves hybrid order for equal coverage.
    return sorted(docs, key=priority, reverse=True)


def _rank_candidates(results, query: str, top_k: int):
    """Apply bounded rank penalties, preserving raw fusion scores."""
    docs = [r for r in results if r[0].chunk_type == "documentation"]
    if not docs:
        return _rank_code(results, query, top_k)
    code = [r for r in results if r[0].chunk_type != "documentation"]
    selected = _rank_docs(docs, query)[: _documentation_slots(query, top_k)]
    ranked = _rank_code(code, query, top_k - len(selected))
    # Put both kinds of evidence early, before the prompt budget can run out.
    if ranked and selected and _query_intent(query) == "mixed":
        return ranked[:1] + selected + ranked[1:]
    return selected + ranked


def _rank_code(results, query: str, top_k: int):
    test_query = re.search(
        r"\b(?:tests?|testing|pytest|fixtures?|coverage)\b|\btest_", query, re.I
    )
    if test_query:
        return results[:top_k]

    ranked = []
    counts = Counter()
    for rank, (chunk, score) in enumerate(results):
        path = chunk.file_path.lower().replace("\\", "/")
        *directories, filename = path.split("/")
        is_test = (
            any(part in {"test", "tests"} for part in directories)
            or filename.startswith("test_")
            or filename.endswith("_test.py")
            or filename == "conftest.py"
        )
        symbol = (path, chunk.parent_name, chunk.name)
        counts[symbol] += 1
        # Keep complementary pieces of a split method, then favor other symbols.
        penalty = (5 if is_test else 0) + (3 if counts[symbol] > 2 else 0)
        ranked.append((rank + penalty, chunk, score))
    ranked.sort(key=lambda item: item[0])
    return [(chunk, score) for _, chunk, score in ranked[:top_k]]


def _source_ref(chunk) -> str:
    """Hosted snapshots pin citations to immutable commits; older indexes use HEAD."""
    sha = getattr(getattr(chunk, "repository", None), "commit_sha", None)
    if isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha):
        return sha
    return "HEAD"


def search_repository(
    repository_url: str,
    query: str,
    session_factory: sessionmaker,
    *,
    embedder: CodeEmbedder,
    top_k: int = 5,
) -> list[SearchHit]:
    """Return ranked source excerpts that remain usable after the session closes."""
    url = normalize_repository_url(repository_url)
    if not isinstance(top_k, int) or isinstance(top_k, bool) or top_k < 1:
        raise ValueError("top_k must be a positive integer.")
    pool_size = top_k + 8
    with trace_span(
        "retrieval", as_type="retriever", metadata={"top_k": top_k}
    ) as span:
        with trace_span("query-embedding", as_type="embedding"):
            vector = embedder.embed_query(query)
        with session_factory() as session:
            with trace_span(
                "hybrid-search", metadata={"candidate_k": max(20, pool_size)}
            ) as hybrid:
                results = search_hybrid_code_chunks(
                    session,
                    query,
                    vector,
                    repository_url=url,
                    top_k=pool_size,
                    candidate_k=max(20, pool_size),
                    documentation=False,
                )
                slots = _documentation_slots(query, top_k)
                if slots:
                    docs = search_hybrid_code_chunks(
                        session,
                        query,
                        vector,
                        top_k=MAX_README_CHUNKS,
                        candidate_k=MAX_README_CHUNKS,
                        repository_url=url,
                        documentation=True,
                    )
                    results = docs + results
                update_observation(hybrid, metadata={"candidate_count": len(results)})
            with trace_span("rank-candidates"):
                hits = [
                    SearchHit(
                        repository_id=chunk.repository_id,
                        chunk_id=chunk.chunk_id,
                        file_path=chunk.file_path,
                        start_line=chunk.start_line,
                        end_line=chunk.end_line,
                        name=chunk.name,
                        parent_name=chunk.parent_name,
                        chunk_type=chunk.chunk_type,
                        content=chunk.content,
                        score=score,
                        source_url=(
                            f"{url}/blob/{_source_ref(chunk)}/{quote(chunk.file_path)}"
                            f"#L{chunk.start_line}-L{chunk.end_line}"
                        ),
                    )
                    for chunk, score in _rank_candidates(results, query, top_k)
                ]
        update_observation(span, metadata={"returned_count": len(hits)})
        return hits
