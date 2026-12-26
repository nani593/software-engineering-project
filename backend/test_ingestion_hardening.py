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
        with patch(
            "backend.ingestion.github_loader._clone_with_windows_timeout"
        ) as windows_clone:
            with pytest.raises(ValueError):
                clone_repository(url, directory=tmp_path)
        windows_clone.assert_not_called()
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


@pytest.mark.parametrize(
    "taskkill_failure",
    [
        OSError("sensitive taskkill detail"),
        subprocess.TimeoutExpired(["taskkill.exe"], 10),
        1,
    ],
)
def test_windows_timeout_taskkill_failures_are_sanitized(
    monkeypatch, taskkill_failure
):
    process = Mock(pid=123, stdout=None, stderr=None)
    process.wait.return_value = 0
    if isinstance(taskkill_failure, (OSError, subprocess.TimeoutExpired)):
        terminate = Mock(side_effect=taskkill_failure)
    else:
        terminate = Mock(return_value=Mock(returncode=taskkill_failure))
    monkeypatch.setattr(github_loader.subprocess, "run", terminate)

    with pytest.raises(
        github_loader.CloneError,
        match="Unable to terminate timed-out Git process tree",
    ) as exc_info:
        github_loader._terminate_windows_process_tree(process)

    assert exc_info.value.__cause__ is not None
    assert "sensitive taskkill detail" not in str(exc_info.value)
    process.wait.assert_called_once_with(
        timeout=github_loader.WINDOWS_PROCESS_WAIT_TIMEOUT_SECONDS
    )
    process.communicate.assert_not_called()


@pytest.mark.skipif(
    github_loader.os.name != "nt",
    reason="Windows subprocess behavior",
)
def test_windows_subprocess_startup_failure_is_sanitized(monkeypatch, tmp_path):
    startup_error = OSError("sensitive executable path")
    start_process = Mock(side_effect=startup_error)
    monkeypatch.setattr(
        github_loader.subprocess, "Popen", start_process
    )

    with pytest.raises(
        github_loader.CloneError,
        match="Repository cloning failed",
    ) as exc_info:
        clone_repository("https://github.com/owner/repo", directory=tmp_path)

    assert exc_info.value.__cause__ is startup_error
    assert "sensitive executable path" not in str(exc_info.value)
    assert start_process.call_args.kwargs["stdin"] is subprocess.DEVNULL
    assert start_process.call_args.kwargs["stdout"] is subprocess.DEVNULL
    assert start_process.call_args.kwargs["stderr"] is subprocess.DEVNULL


@pytest.mark.parametrize(
    "final_wait",
    [0, subprocess.TimeoutExpired(["git"], 5)],
)
def test_windows_cleanup_is_bounded_with_open_pipe_handles(
    monkeypatch, final_wait
):
    process = Mock(pid=123)
    process.stdout = Mock()
    process.stderr = Mock()
    process.wait.side_effect = [
        subprocess.TimeoutExpired(["git"], 5),
        final_wait,
    ]
    monkeypatch.setattr(
        github_loader.subprocess, "run", Mock(return_value=Mock(returncode=0))
    )

    with pytest.raises(
        github_loader.CloneError,
        match="Unable to terminate timed-out Git process tree",
    ):
        github_loader._terminate_windows_process_tree(process)

    assert process.wait.call_args_list[0].kwargs == {
        "timeout": github_loader.WINDOWS_PROCESS_WAIT_TIMEOUT_SECONDS
    }
    assert process.wait.call_args_list[1].kwargs == {
        "timeout": github_loader.WINDOWS_PROCESS_WAIT_TIMEOUT_SECONDS
    }
    process.kill.assert_called_once()
    process.communicate.assert_not_called()
    process.stdout.close.assert_called_once()
    process.stderr.close.assert_called_once()
