from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from backend import evaluation


def test_evaluation_preserves_chunk_ranks_and_counts_each_file_once(monkeypatch):
    hits = [SimpleNamespace(file_path=p) for p in ["x.py", "a.py", "a.py"]]
    search = Mock(side_effect=[hits, [], hits])
    monkeypatch.setattr(evaluation, "search_repository", search)
    monkeypatch.setattr(
        evaluation, "perf_counter", Mock(side_effect=[0, 0.01, 1, 1.02, 2, 2.06])
    )
    cases = [
        {"query": "partial", "expected_files": ["a.py", "b.py"]},
        {"query": "miss", "expected_files": ["x.py"]},
        {"query": "both", "expected_files": ["x.py", "a.py"]},
    ]
    factory, embedder = Mock(), Mock()
    report = evaluation.evaluate_repository(
        "url", cases, factory, embedder=embedder, top_k=3
    )
    assert search.call_args_list == [
        call("url", case["query"], factory, embedder=embedder, top_k=3)
        for case in cases
    ]
    assert report["hit_rate"] == pytest.approx(2 / 3)
    assert report["mean_reciprocal_rank"] == 0.5
    assert report["mean_recall"] == 0.5
    assert report["mean_retrieval_ms"] == pytest.approx(30)
    assert report["p95_retrieval_ms"] == pytest.approx(60)
    assert [row["retrieval_ms"] for row in report["results"]] == pytest.approx(
        [10, 20, 60]
    )
    partial, miss, both = report["results"]
    assert partial["missing_files"] == ["b.py"]
    assert partial["first_relevant_rank"] == 2
    assert miss["first_relevant_rank"] is None
    assert both["recall"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {},
        [None],
        [{"query": "q"}],
        [{"query": " ", "expected_files": ["a"]}],
        *[{"query": "q", "expected_files": value} for value in ([], "a", [1], [" "])],
    ],
)
def test_invalid_cases(bad):
    with pytest.raises(ValueError):
        evaluation.validate_cases(bad)


def test_cli_rejects_invalid_url_before_loading_model(monkeypatch, capsys, tmp_path):
    cases = tmp_path / "cases.json"
    cases.write_text('[{"query":"q","expected_files":["a.py"]}]', encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["evaluation", "invalid", str(cases)])
    model = Mock()
    monkeypatch.setattr(evaluation, "CodeEmbedder", model)
    with pytest.raises(SystemExit) as error:
        evaluation.main()
    assert error.value.code == 2
    assert "Invalid GitHub repository URL" in capsys.readouterr().err
    model.assert_not_called()


def test_opt_in_evaluation_scores_attach_to_case_span_without_query_text(monkeypatch):
    from contextlib import contextmanager

    span = Mock()
    started = []

    @contextmanager
    def trace(name, **kwargs):
        started.append((name, kwargs))
        yield span

    monkeypatch.setattr(evaluation, "trace_span", trace)
    monkeypatch.setattr(
        evaluation,
        "search_repository",
        Mock(return_value=[SimpleNamespace(file_path="a.py")]),
    )
    score = Mock()
    monkeypatch.setattr(evaluation, "score_trace", score)
    cases = [{"query": "private prompt", "expected_files": ["a.py", "b.py"]}]
    report = evaluation.evaluate_repository(
        "url", cases, Mock(), embedder=Mock(), top_k=5, langfuse_scores=True
    )
    assert report["mean_recall"] == 0.5
    assert started[0][1].pop("session_id").version == 4
    assert started == [
        (
            "retrieval-evaluation-case",
            {"metadata": {"case_id": 1, "top_k": 5}, "as_type": "span"},
        )
    ]
    assert score.call_args_list == [
        call(span, "retrieval-recall", 0.5),
        call(span, "retrieval-hit", 1.0),
        call(span, "retrieval-reciprocal-rank", 1.0),
    ]


def test_cli_invalid_metric_threshold_does_not_load_model(monkeypatch):
    model = Mock()
    monkeypatch.setattr(evaluation, "CodeEmbedder", model)
    monkeypatch.setattr(
        "sys.argv",
        ["evaluation", "https://github.com/o/r", "cases.json", "--min-recall", "1.2"],
    )
    with pytest.raises(SystemExit) as exc:
        evaluation.main()
    assert exc.value.code == 2
    model.assert_not_called()


def test_cli_exits_nonzero_for_regression_and_disposes_engine(monkeypatch, tmp_path):
    cases = tmp_path / "cases.json"
    cases.write_text('[{"query":"q","expected_files":["a.py"]}]', encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        ["evaluation", "https://github.com/o/r", str(cases), "--min-recall", "0.8"],
    )
    engine = Mock()
    monkeypatch.setattr(evaluation, "create_database_engine", lambda: engine)
    monkeypatch.setattr(evaluation, "create_session_factory", Mock())
    monkeypatch.setattr(evaluation, "CodeEmbedder", Mock())
    monkeypatch.setattr(
        evaluation,
        "evaluate_repository",
        Mock(
            return_value={"mean_recall": 0.5, "mean_reciprocal_rank": 1, "hit_rate": 1}
        ),
    )
    with pytest.raises(SystemExit, match="Retrieval regression: mean_recall"):
        evaluation.main()
    engine.dispose.assert_called_once()
