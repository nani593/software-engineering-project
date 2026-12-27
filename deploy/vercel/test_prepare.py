"""Deployment staging is allowlisted and never follows off-tree sources."""

import pytest

from deploy.vercel import prepare as stage


def test_prepare_excludes_frontend_development_files(tmp_path, monkeypatch):
    root = tmp_path / "source"
    backend = root / "backend"
    frontend = root / "frontend" / "public"
    backend.mkdir(parents=True)
    frontend.mkdir(parents=True)
    (backend / "runtime.py").write_text("x = 1", encoding="utf-8")
    (backend / "test_runtime.py").write_text("x = 2", encoding="utf-8")
    for name in ("atlas.svg", "client.js", "style.css"):
        (frontend / name).write_text(name, encoding="utf-8")
    (frontend / ".env").write_text("FIXTURE=not-a-secret", encoding="utf-8")
    (root / "frontend" / "browser_test.js").write_text("test", encoding="utf-8")
    monkeypatch.setattr(stage, "ROOT", root)

    output = tmp_path / "out"
    stage.prepare(output, defer_model_download=True)
    assert (output / "backend/runtime.py").is_file()
    assert not (output / "backend/test_runtime.py").exists()
    assert set(p.name for p in (output / "frontend/public").iterdir()) == {
        "atlas.svg",
        "client.js",
        "style.css",
        "app.js",
    }
    assert not (output / "frontend/browser_test.js").exists()
    assert all(
        (output / name).is_file()
        for name in (
            "hosted_auth.py",
            "hosted_github_oauth.py",
            "hosted_session_store.py",
            "hosted_search_policy.py",
            "hosted_role_policy.py",
        )
    )


def test_copy_rejects_off_tree_and_symlink(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("fixture", encoding="utf-8")
    output = tmp_path / "output.txt"
    with pytest.raises(ValueError, match="Unsafe staging input"):
        stage._copy_runtime(outside, output, allowed)
    link = allowed / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Symlink creation unavailable in this environment")
    with pytest.raises(ValueError, match="Unsafe staging input"):
        stage._copy_runtime(link, output, allowed)
    assert not output.exists()
