import gzip
import io
import json
import tarfile

import httpx
import pytest

from backend.ingestion import hosted_archive as a


def make_archive(files, links=()):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as tar:
        for name, value in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(value)
            tar.addfile(member, io.BytesIO(value))
        for name, target in links:
            member = tarfile.TarInfo(name)
            member.type = tarfile.SYMTYPE
            member.linkname = target
            tar.addfile(member)
    return b.getvalue()


def test_only_selected_sources_are_materialized(tmp_path, monkeypatch):
    monkeypatch.setenv("INDEX_README_ENABLED", "true")
    archive = make_archive(
        {
            "root/a.py": b"def f(): pass",
            "root/README.md": b"# Docs",
            "root/.env": b"x",
            "root/.git/config": b"x",
            "root/sub/readme.md": b"x",
            "root/venv/b.py": b"x",
        },
        [("root/link.py", "../../outside.py")],
    )
    assert a.extract_hosted_archive(archive, tmp_path) == 2
    assert {
        p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()
    } == {"a.py", "README.md"}


@pytest.mark.parametrize(
    "name",
    [
        "root/../outside.py",
        "/outside.py",
        "root/..\\outside.py",
        "root/C:/file.py",
        "root/CON.py",
    ],
)
def test_path_traversal_and_windows_unsafe_paths(tmp_path, name):
    with pytest.raises(a.HostedArchiveError):
        a.extract_hosted_archive(make_archive({name: b"x"}), tmp_path / "extract")
    assert not (tmp_path / "outside.py").exists()


def test_detectable_secret_refused(tmp_path):
    with pytest.raises(a.HostedArchiveError, match="credential"):
        a.extract_hosted_archive(
            make_archive({"root/a.py": b"x='gsk_" + b"A" * 40 + b"'"}), tmp_path
        )


def test_duplicate_case_insensitive_paths_refused(tmp_path):
    with pytest.raises(a.HostedArchiveError, match="Duplicate"):
        a.extract_hosted_archive(
            make_archive({"root/a.py": b"x", "root/A.py": b"y"}), tmp_path
        )


def test_expanded_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "MAX_EXPANDED_BYTES", 1000)
    with pytest.raises(a.HostedArchiveError, match="Expanded"):
        a.extract_hosted_archive(gzip.compress(b"x" * 1001), tmp_path)


def test_file_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "MAX_FILE_BYTES", 5)
    with pytest.raises(a.HostedArchiveError, match="file/byte"):
        a.extract_hosted_archive(make_archive({"root/a.py": b"123456"}), tmp_path)


def test_file_count_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "MAX_SOURCE_FILES", 1)
    with pytest.raises(a.HostedArchiveError, match="file/byte"):
        a.extract_hosted_archive(
            make_archive({"root/a.py": b"x", "root/b.py": b"y"}), tmp_path
        )


def test_fetch_pins_sha_and_fixed_hosts(tmp_path):
    sha = "a" * 40
    seen = []

    def handler(req):
        seen.append(str(req.url))
        if req.url.host == "codeload.github.com":
            return httpx.Response(
                200,
                stream=httpx.ByteStream(make_archive({"root/a.py": b"def f(): pass"})),
            )
        if req.url.path.endswith("/commits"):
            data = [{"sha": sha}]
        else:
            data = {"private": False, "size": 1}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(data).encode()))

    with httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as client:
        snapshot = a.fetch_hosted_snapshot(
            "https://github.com/Owner/Repo.git", tmp_path, client=client
        )
    assert snapshot.commit_sha == sha and snapshot.files == 1
    assert seen == [
        "https://api.github.com/repos/owner/repo",
        "https://api.github.com/repos/owner/repo/commits?per_page=1",
        f"https://codeload.github.com/owner/repo/tar.gz/{sha}",
    ]


def test_private_repo_rejected(tmp_path):
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, stream=httpx.ByteStream(b'{"private":true,"size":1}')
            )
        )
    ) as client:
        with pytest.raises(a.HostedArchiveError, match="small public"):
            a.fetch_hosted_snapshot(
                "https://github.com/owner/repo", tmp_path, client=client
            )


def test_redirect_refused(tmp_path):
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                302, headers={"location": "https://example.invalid/"}
            )
        ),
        follow_redirects=False,
    ) as client:
        with pytest.raises(a.HostedArchiveError):
            a.fetch_hosted_snapshot(
                "https://github.com/owner/repo", tmp_path, client=client
            )


def test_hosted_readme_disabled_only_extracts_python(tmp_path, monkeypatch):
    monkeypatch.setenv("INDEX_README_ENABLED", "false")
    payload = make_archive(
        {"root/example.py": b"def f(): pass", "root/README.md": b"# Docs"}
    )
    assert a.extract_hosted_archive(payload, tmp_path) == 1
    assert (tmp_path / "example.py").is_file()
    assert not (tmp_path / "README.md").exists()
