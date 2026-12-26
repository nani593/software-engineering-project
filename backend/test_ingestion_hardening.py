from unittest.mock import patch

import pytest

from backend.ingestion.file_filter import discover_files
from backend.ingestion.github_loader import clone_repository


def test_sensitive_files_and_case_insensitive_directories(tmp_path):
    for name in ("main.py", ".env.staging.json", "credentials.json", "secrets.yaml"):
        (tmp_path / name).write_text("example", encoding="utf-8")
    ignored = tmp_path / "NODE_MODULES"
    ignored.mkdir()
    (ignored / "module.py").write_text("example", encoding="utf-8")
    assert discover_files(str(tmp_path)) == [tmp_path / "main.py"]


@pytest.mark.parametrize("url", [
    "http://github.com/owner/repo",
    "https://github.com.evil.example/owner/repo",
    "https://github.com/owner/../repo",
    "file:///tmp/repo",
])
def test_unsafe_clone_urls_rejected(url, tmp_path):
    with patch("backend.ingestion.github_loader.Repo.clone_from") as clone:
        with pytest.raises(ValueError):
            clone_repository(url, directory=tmp_path)
        clone.assert_not_called()


def test_clone_security_configuration(tmp_path):
    with patch("backend.ingestion.github_loader.Repo.clone_from") as clone:
        clone_repository("https://github.com/owner/repo", directory=tmp_path)
    kwargs = clone.call_args.kwargs
    assert kwargs["kill_after_timeout"] == 120
    assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "https"
    assert kwargs["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
    assert kwargs["env"]["GIT_CONFIG_VALUE_1"] == "false"
