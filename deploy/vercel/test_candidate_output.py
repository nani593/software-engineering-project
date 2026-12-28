"""Regression tests for pinned Vercel CLI's deployment-list output."""

from copy import deepcopy

import pytest

from deploy.vercel.candidate_output import candidate_url

COMMIT = "a" * 40
RUN = "123456-1"
URL = "code-atlas-example-team.vercel.app"


@pytest.fixture
def candidate():
    return {
        "id": "dpl_abc123",
        "url": URL,
        "name": "code-atlas",
        "state": "READY",
        "target": "production",
        "current": False,
        "meta": {"atlasCommit": COMMIT, "atlasReleaseRun": RUN},
    }


@pytest.mark.parametrize("prefix", ["", "https://"])
def test_normalizes_bare_or_https_url(candidate, prefix):
    candidate["url"] = prefix + URL
    assert candidate_url({"deployments": [candidate]}, COMMIT, RUN) == (
        "https://" + URL
    )


def test_ignores_other_attempt_and_commit(candidate):
    stale = deepcopy(candidate)
    stale["meta"]["atlasReleaseRun"] = "123456-0"
    other = deepcopy(candidate)
    other["meta"]["atlasCommit"] = "b" * 40
    assert candidate_url({"deployments": [stale, other, candidate]}, COMMIT, RUN)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("state", "BUILDING"),
        ("target", "preview"),
        ("current", True),
        ("current", None),
        ("id", "not-a-deployment-id"),
        ("url", "http://code-atlas.vercel.app"),
        ("url", "https://code-atlas.vercel.app.evil.example"),
        ("url", "https://code-atlas.vercel.app/path"),
        ("url", "https://code-atlas.vercel.app\nother"),
    ],
)
def test_rejects_unready_published_or_invalid_candidate(candidate, key, value):
    candidate[key] = value
    with pytest.raises(ValueError):
        candidate_url({"deployments": [candidate]}, COMMIT, RUN)


def test_fails_on_missing_or_ambiguous_candidate(candidate):
    for listing in ({}, {"deployments": []}, {"deployments": [candidate] * 2}):
        with pytest.raises(ValueError):
            candidate_url(listing, COMMIT, RUN)
