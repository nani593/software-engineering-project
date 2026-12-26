"""Pinned retrieval regressions. Network and model downloads require explicit opt-in."""

import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from git import Repo
from sqlalchemy.orm import sessionmaker

from backend.ingestion import pipeline
from backend.ingestion.github_loader import CLONE_TIMEOUT_SECONDS, clone_repository
from backend.search import search_repository

CASES = Path(__file__).parents[1] / "configs" / "retrieval_regressions.json"
SUITES = json.loads(CASES.read_text(encoding="utf-8"))


def test_benchmark_manifest():
    assert len({s["repository"] for s in SUITES}) == len(SUITES) == 3
    for suite in SUITES:
        assert re.fullmatch("[0-9a-f]{40}", suite["commit"])
        assert len({c["query"] for c in suite["cases"]}) == len(suite["cases"]) == 10
        for case in suite["cases"]:
            path = Path(case["path"])
            assert not path.is_absolute() and ".." not in path.parts
            assert path.suffix == ".py" and case["line"] > 0
            rank = case["baseline_rank"]
            assert rank is None or 1 <= rank <= 5


def _rank(hits, case, evidence):
    for rank, hit in enumerate(hits, 1):
        if (
            hit.file_path == case["path"]
            and hit.start_line <= case["line"] <= hit.end_line
            and evidence in hit.content
        ):
            return rank
    return None


def test_rank_requires_source_text_and_line():
    case = {"path": "job.py", "line": 22}
    hits = [
        SimpleNamespace(file_path="job.py", start_line=1, end_line=4, content="run()"),
        SimpleNamespace(file_path="job.py", start_line=20, end_line=22, content="skip"),
        SimpleNamespace(
            file_path="job.py", start_line=22, end_line=24, content="run()"
        ),
    ]
    assert _rank(hits, case, "run()") == 3
    assert _rank(hits[:2], case, "run()") is None


def _checkout(suite, directory):
    path = Path(clone_repository(suite["repository"], directory=directory))
    commit = suite["commit"]
    with Repo(path) as repo:
        if repo.head.commit.hexsha != commit:
            # A shallow default-branch clone may have advanced since labeling.
            assert re.fullmatch("[0-9a-f]{40}", commit)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "http.followRedirects=false",
                    "-c",
                    "credential.helper=",
                    "fetch",
                    "--depth=1",
                    "origin",
                    commit,
                ],
                cwd=path,
                check=True,
                timeout=CLONE_TIMEOUT_SECONDS,
                env={
                    **os.environ,
                    "GIT_ALLOW_PROTOCOL": "https",
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                },
            )
            repo.git.checkout("--detach", commit)
        assert repo.head.commit.hexsha == commit
    return path


@pytest.fixture(scope="module")
def retrieval_model():
    return pipeline.CodeEmbedder()


@pytest.mark.integration
@pytest.mark.retrieval_benchmark
@pytest.mark.parametrize(
    "suite", SUITES, ids=[s["repository"].split("/")[-1] for s in SUITES]
)
def test_pinned_repository(suite, test_engine, tmp_path, monkeypatch, retrieval_model):
    monkeypatch.delenv("RETRIEVAL_TERM_PAIR_FALLBACK", raising=False)
    url = suite["repository"]
    path = _checkout(suite, tmp_path)
    regressions = []
    ranks = []
    # Keep the real indexer and retrieval stack. Roll back the entire snapshot.
    with test_engine.connect() as connection:
        connection.begin()
        factory = sessionmaker(connection, join_transaction_mode="create_savepoint")
        with patch.object(pipeline, "clone_repository", return_value=str(path)):
            result = pipeline.index_repository(url, factory, embedder=retrieval_model)
        for case in suite["cases"]:
            source = (path / case["path"]).resolve()
            assert source.is_relative_to(path.resolve())
            evidence = (
                source.read_text(encoding="utf-8")
                .splitlines()[case["line"] - 1]
                .strip()
            )
            assert evidence
            hits = search_repository(
                url, case["query"], factory, embedder=retrieval_model
            )
            rank = _rank(hits, case, evidence)
            ranks.append(rank)
            baseline = case["baseline_rank"]
            if baseline is not None and (rank is None or rank > baseline):
                regressions.append((case["query"], baseline, rank))
    print(url, result.chunks_indexed, "chunks, ranks:", ranks)
    assert not regressions, regressions
