import subprocess
from unittest.mock import Mock, patch

import pytest

from backend.ingestion import github_loader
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
    if github_loader.os.name == "nt":
        clone_path = "backend.ingestion.github_loader._clone_with_windows_timeout"
    else:
        clone_path = "backend.ingestion.github_loader.Repo.clone_from"
    with patch(clone_path) as clone:
        clone_repository("https://github.com/owner/repo", directory=tmp_path)
    kwargs = clone.call_args.kwargs
    assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == "https"
    assert kwargs["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
    assert kwargs["env"]["GIT_CONFIG_VALUE_1"] == "false"
    if github_loader.os.name == "nt":
        assert kwargs["timeout"] == 120
    else:
        assert kwargs["kill_after_timeout"] == 120


def test_windows_clone_timeout_terminates_process_tree(monkeypatch, tmp_path):
    process = Mock(pid=123)
    process.poll.return_value = None
    process.communicate.side_effect = [
        subprocess.TimeoutExpired(["git"], 120),
        (b"", b""),
    ]
    monkeypatch.setattr(
        github_loader.subprocess, "Popen", Mock(return_value=process)
    )
    terminate = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(github_loader.subprocess, "run", terminate)

    with pytest.raises(subprocess.TimeoutExpired):
        github_loader._clone_with_windows_timeout(
            "https://github.com/owner/repo",
            tmp_path / "owner_repo",
            env={},
            timeout=120,
        )

    assert terminate.call_args.args[0] == [
        "taskkill.exe",
        "/PID",
        "123",
        "/T",
        "/F",
    ]
    process.communicate.assert_called_with()
    process.kill.assert_not_called()
