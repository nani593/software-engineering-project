"""Local HTTP interface for the repository assistant."""

from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from groq import APIError, APITimeoutError, RateLimitError
from langchain_core.language_models import BaseChatModel
from pydantic import UUID4, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from backend.answer import (
    DEFAULT_PROMPT_BUDGET,
    Answer,
    ContextBudgetError,
    InvalidModelResponseError,
    generate_answer,
    retrieval_question,
)
from backend.core.llm import MissingLLMConfiguration
from backend.core.observability import flush_langfuse, trace_span, update_observation
from backend.ingestion.embedder import CodeEmbedder
from backend.ingestion.github_loader import CloneError, normalize_repository_url
from backend.ingestion.pipeline import IndexResult, index_repository
from backend.search import SearchHit, search_repository
from backend.storage.database import create_database_engine, create_session_factory
from backend.storage.models import Repository


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    @field_validator("*")
    @classmethod
    def reject_null_bytes(cls, value):
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Null bytes are not permitted.")
        return value


class IndexRequest(RequestBody):
    repository_url: str = Field(max_length=500)

    @field_validator("repository_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = normalize_repository_url(value)
        if len(url.rsplit("/", 1)[1]) > 255:
            raise ValueError("Repository name is too long.")
        return url


class QueryRequest(RequestBody):
    top_k: int = Field(default=5, ge=1, le=50)
    session_id: UUID4 | None = Field(default=None, strict=False)
    user_id: UUID4 | None = Field(default=None, strict=False)


class SearchRequest(QueryRequest):
    query: str = Field(min_length=1, max_length=4096)


class AskRequest(QueryRequest):
    question: str = Field(min_length=1, max_length=4096)
    prompt_budget: int = Field(default=DEFAULT_PROMPT_BUDGET, ge=1, le=65536)
    history: list[str] = Field(default_factory=list, max_length=2)

    @field_validator("history")
    @classmethod
    def validate_history(cls, questions: list[str]) -> list[str]:
        for prior in questions:
            if not prior.strip() or "\x00" in prior or len(prior.encode("utf-8")) > 512:
                raise ValueError("Each prior question must be 1 to 512 UTF-8 bytes.")
        return [prior.strip() for prior in questions]


@dataclass(frozen=True)
class AskExecution:
    top_k: int
    prompt_budget: int
    llm: BaseChatModel
    mentor: bool = False


class RepositoryInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    url: str
    name: str
    created_at: datetime


def _repository(factory: sessionmaker, repository_id: UUID) -> RepositoryInfo:
    with factory() as session:
        row = session.get(Repository, repository_id)
        if row is None:
            raise HTTPException(404, "Repository not found.")
        return RepositoryInfo.model_validate(row)


def _indexed_url(request: Request, repository_id: UUID) -> str:
    url = _repository(request.state.sessions, repository_id).url
    try:
        if normalize_repository_url(url) == url:
            return url
    except ValueError:
        pass
    raise HTTPException(409, "Stored repository URL requires migration.")


@contextmanager
def _write_slot(request: Request):
    # The local server permits one snapshot mutation at a time.
    lock = request.state.write_lock
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "Another repository update is running.")
    try:
        yield
    finally:
        lock.release()


def create_app(
    session_factory: sessionmaker | None = None,
    *,
    embedder: CodeEmbedder | None = None,
    read_only_snapshot: bool = False,
    ask_policy: Callable[[AskRequest], AskExecution] | None = None,
    search_policy: Callable[[SearchRequest, Request], SearchRequest] | None = None,
    ask_request_policy: Callable[[AskRequest, Request], AskRequest] | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = None
        if session_factory is None:
            engine = (
                create_database_engine(read_only_snapshot=True)
                if read_only_snapshot
                else create_database_engine()
            )
        model = embedder
        model_lock = Lock()

        def get_embedder():
            nonlocal model
            with model_lock:
                if model is None:
                    try:
                        model = CodeEmbedder()
                    except (OSError, RuntimeError, ValueError) as exc:
                        raise HTTPException(
                            503, "Embedding model unavailable."
                        ) from exc
                return model

        try:
            yield {
                "sessions": session_factory or create_session_factory(engine),
                "get_embedder": get_embedder,
                "write_lock": Lock(),
            }
        finally:
            try:
                flush_langfuse()
            finally:
                if engine is not None:
                    engine.dispose()

    api = FastAPI(title="Repository Code Assistant", lifespan=lifespan)
    public = Path(__file__).resolve().parents[1] / "frontend" / "public"
    api.mount("/ui", StaticFiles(directory=public), name="ui")

    @api.get("/", include_in_schema=False)
    def workspace():
        return FileResponse(
            public.parent / "index.html",
            headers={
                "Content-Security-Policy": (
                    "default-src 'self'; object-src 'none'; base-uri 'none'; "
                    "frame-ancestors 'none'; form-action 'self'"
                ),
                "Cache-Control": "no-cache",
            },
        )

    # Keep SQL, Git diagnostics and provider payloads out of HTTP responses.
    def error_handler(status: int, detail: str):
        async def handler(request: Request, exc: Exception):
            return JSONResponse({"detail": detail}, status_code=status)

        return handler

    for error, status, detail in [
        (IntegrityError, 409, "Repository update conflict."),
        (SQLAlchemyError, 503, "Database unavailable."),
        (CloneError, 502, "Unable to clone repository."),
        (MissingLLMConfiguration, 503, "Answer provider is not configured."),
        (InvalidModelResponseError, 502, "Invalid answer from provider."),
        (ContextBudgetError, 422, "Prompt budget cannot fit the evidence."),
        (RateLimitError, 429, "Answer provider rate limit reached."),
        (APITimeoutError, 504, "Answer provider timed out."),
        (TimeoutError, 504, "Operation timed out."),
        (APIError, 502, "Answer provider failed."),
    ]:
        api.add_exception_handler(error, error_handler(status, detail))

    @api.get("/health")
    def health(request: Request):
        with request.state.sessions() as session:
            session.execute(text("SELECT 1"))
        return {"status": "ok"}

    @api.get("/repositories")
    def repositories(
        request: Request,
        limit: int = Query(50, ge=1, le=100),
        offset: int = Query(0, ge=0, le=2**63 - 1),
    ) -> list[RepositoryInfo]:
        with request.state.sessions() as session:
            rows = session.scalars(
                select(Repository).order_by(Repository.url).limit(limit).offset(offset)
            )
            return [RepositoryInfo.model_validate(row) for row in rows]

    @api.get("/repositories/{repository_id}")
    def details(repository_id: UUID, request: Request) -> RepositoryInfo:
        return _repository(request.state.sessions, repository_id)

    def index(url: str, request: Request) -> IndexResult:
        model = request.state.get_embedder()
        try:
            return index_repository(url, request.state.sessions, embedder=model)
        except ValueError as exc:
            raise HTTPException(422, "Cannot index this Python repository.") from exc

    @api.post("/repositories", status_code=201)
    def create(body: IndexRequest, request: Request) -> IndexResult:
        with _write_slot(request):
            with request.state.sessions() as session:
                existing = session.scalar(
                    select(Repository.id).where(Repository.url == body.repository_url)
                )
            if existing is not None:
                raise HTTPException(409, "Repository already indexed. Use refresh.")
            return index(body.repository_url, request)

    @api.post("/repositories/{repository_id}/refresh")
    def refresh(repository_id: UUID, request: Request) -> IndexResult:
        with _write_slot(request):
            return index(_indexed_url(request, repository_id), request)

    @api.delete("/repositories/{repository_id}", status_code=204)
    def remove(repository_id: UUID, request: Request) -> Response:
        with _write_slot(request), request.state.sessions.begin() as session:
            removed = session.scalar(
                delete(Repository)
                .where(Repository.id == repository_id)
                .returning(Repository.id)
            )
            if removed is None:
                raise HTTPException(404, "Repository not found.")
        return Response(status_code=204)

    def retrieve(
        request: Request, repository_id: UUID, query: str, top_k: int
    ) -> list[SearchHit]:
        url = _indexed_url(request, repository_id)
        model = request.state.get_embedder()
        try:
            hits = search_repository(
                url,
                query,
                request.state.sessions,
                embedder=model,
                top_k=top_k,
            )
        except ValueError as exc:
            raise HTTPException(422, "Invalid search input.") from exc
        if any(hit.repository_id != repository_id for hit in hits):
            raise HTTPException(409, "Repository changed during retrieval.")
        return hits

    @api.post("/repositories/{repository_id}/search")
    def search(
        repository_id: UUID, body: SearchRequest, request: Request
    ) -> list[SearchHit]:
        body = search_policy(body, request) if search_policy else body
        with trace_span(
            "rag-search",
            as_type="chain",
            metadata={"top_k": body.top_k},
            session_id=body.session_id,
            user_id=body.user_id,
        ):
            return retrieve(request, repository_id, body.query, body.top_k)

    @api.post("/repositories/{repository_id}/ask")
    def ask(repository_id: UUID, body: AskRequest, request: Request) -> Answer:
        body = ask_request_policy(body, request) if ask_request_policy else body
        execution = ask_policy(body) if ask_policy else None
        top_k = execution.top_k if execution else body.top_k
        prompt_budget = execution.prompt_budget if execution else body.prompt_budget
        with trace_span(
            "rag-ask",
            as_type="chain",
            metadata={"top_k": top_k},
            session_id=body.session_id,
            user_id=body.user_id,
        ) as span:
            mentor = execution.mentor if execution else True
            history = body.history if mentor else []
            query = retrieval_question(body.question, history)
            hits = retrieve(request, repository_id, query, top_k)
            if execution:
                result = generate_answer(
                    body.question,
                    hits,
                    prompt_budget=prompt_budget,
                    llm=execution.llm,
                    mentor=mentor,
                    history=history,
                )
            else:
                result = generate_answer(
                    body.question,
                    hits,
                    prompt_budget=prompt_budget,
                    mentor=mentor,
                    history=history,
                )
            update_observation(
                span,
                metadata={
                    "citation_count": len(result.sources),
                    "abstained": not result.sources,
                },
            )
            return result

    return api


app = create_app()
