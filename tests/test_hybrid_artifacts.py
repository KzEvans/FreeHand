"""Opt-in artifact provenance and byte pages; all inputs are local synthetic fixtures."""
from __future__ import annotations

import hashlib
import os

import pytest

from freehand.hybrid import artifacts


def test_capture_matches_bytes_and_recheck_detects_same_size_replacement(tmp_path):
    content = "正文 wording\n".encode()
    sub = tmp_path / "public"
    sub.mkdir()
    source = sub / "notes.md"
    source.write_bytes(content)
    out = artifacts.capture(tmp_path, "public/notes.md")
    assert out == {"path": "public/notes.md", "size": len(content),
                   "version": "sha256:" + hashlib.sha256(content).hexdigest()}
    assert artifacts.recheck(tmp_path, out["path"], version=out["version"]) == {**out, "matches": True}
    source.write_bytes("结论 wording\n".encode())
    assert artifacts.recheck(tmp_path, out["path"], version=out["version"])["matches"] is False
    with pytest.raises(artifacts.ArtifactChanged):
        artifacts.excerpt(tmp_path, out["path"], version=out["version"])
    assert artifacts.capture(tmp_path, out["path"])["size"] == out["size"]


def test_utf8_pagination_respects_bytes_exact_boundaries(tmp_path):
    path = tmp_path / "facts.txt"
    contents = "abc😀中界\n"
    path.write_text(contents, encoding="utf-8")
    pinned = artifacts.capture(tmp_path, path.name)
    read = []
    offset = 0
    while offset is not None:
        chunk = artifacts.excerpt(tmp_path, path.name, version=pinned["version"], offset=offset, limit=4)
        assert chunk["version"] == pinned["version"]
        assert chunk["offset"] == offset and len(chunk["text"].encode("utf-8")) <= 4
        assert chunk["has_more"] is (chunk["next_offset"] is not None)
        offset = chunk["next_offset"]
        read.append(chunk["text"])
    assert read == ["abc", "😀", "中", "界\n"]
    end = artifacts.excerpt(tmp_path, path.name, version=pinned["version"], offset=pinned["size"])
    assert end["text"] == "" and end["has_more"] is False
    with pytest.raises(artifacts.ArtifactError, match="offset"):
        artifacts.excerpt(tmp_path, path.name, version=pinned["version"], offset=4)
    with pytest.raises(artifacts.ArtifactError, match="offset"):
        artifacts.excerpt(tmp_path, path.name, version=pinned["version"], offset=pinned["size"] + 1)


@pytest.mark.parametrize("bad", [
    "", ".", "../report.md", "/etc/passwd", "a/../../report.md", "a//b.md", "a/./b.md", "a/", "a\\b.txt",
    ".git/config", ".freehand/auth.json", ".env", "vault/.history/note.md", "Auth.json",
    "settings/API-key.json", "credentials.txt", "secrets.enc", "sample/private.key", "tokens/session.txt",
    "apiKey.json", "keypair.pem", "id_ed25519", "fake%2fpath:unsafe.md", "fake\u202ereport.md", "fake\0report.md",
])
def test_rejects_unapproved_or_ambiguous_names_before_reading(tmp_path, monkeypatch, bad):
    def unexpected(*_args, **_kw):
        pytest.fail("unsafe path opened")

    monkeypatch.setattr("freehand.hybrid.artifacts.os.open", unexpected)
    with pytest.raises(artifacts.ArtifactError):
        artifacts.capture(tmp_path, bad)


def test_symlinks_hardlinks_and_special_items_are_refused(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    real = tmp_path / "outside.md"
    real.write_text("Not in work.", encoding="utf-8")
    (root / "symbolic.md").symlink_to(real)
    (root / "folder").symlink_to(tmp_path, target_is_directory=True)
    os.link(real, root / "other-copy.md")
    os.mkfifo(root / "stream")
    alias = tmp_path / "workspace-alias"
    alias.symlink_to(root, target_is_directory=True)
    (root / "good.md").write_text("Good data.", encoding="utf-8")
    for relative in ("symbolic.md", "folder/outside.md", "other-copy.md", "stream"):
        with pytest.raises(artifacts.ArtifactError):
            artifacts.capture(root, relative)
    with pytest.raises(artifacts.ArtifactError):
        artifacts.capture(alias, "good.md")


def test_binary_can_be_identified_but_not_excerpted(tmp_path):
    path = tmp_path / "plot.bin"
    path.write_bytes(b"PNG\xff\x00\xfe")
    pinned = artifacts.capture(tmp_path, path.name)
    assert pinned["size"] == 6
    with pytest.raises(artifacts.ArtifactError, match="UTF-8|text extraction"):
        artifacts.excerpt(tmp_path, path.name, version=pinned["version"])


def test_excerpt_does_not_return_other_pages_of_secret_bearing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "_CHUNK", 64)
    file = tmp_path / "apparently-public.txt"
    # This placeholder never authenticates; split the marker across decoder windows.
    file.write_text("A" * 58 + "\n-----BEGIN PRIVATE KEY-----\nSYNTHETIC\n", encoding="utf-8")
    version = artifacts.capture(tmp_path, file.name)["version"]
    with pytest.raises(artifacts.ArtifactError, match="not eligible"):
        artifacts.excerpt(tmp_path, file.name, version=version, offset=0, limit=4)


def test_missing_bounds_invalid_version_and_race_are_explicit(tmp_path, monkeypatch):
    source = tmp_path / "result.md"
    source.write_bytes(b"alpha beta")
    version = artifacts.capture(tmp_path, source.name)["version"]
    with pytest.raises(artifacts.ArtifactError, match="version"):
        artifacts.excerpt(tmp_path, source.name, version="latest")
    with pytest.raises(artifacts.ArtifactError, match="limits"):
        artifacts.excerpt(tmp_path, source.name, version=version, limit=3)
    with pytest.raises(artifacts.ArtifactError, match="offset"):
        artifacts.excerpt(tmp_path, source.name, version=version, offset=True)
    monkeypatch.setattr(artifacts, "MAX_FILE_BYTES", 8)
    with pytest.raises(artifacts.ArtifactError, match="hashing limit"):
        artifacts.capture(tmp_path, source.name)
    monkeypatch.undo()

    original = os.read
    changed = False

    def replace_ahead(fd, n):
        nonlocal changed
        if not changed:
            changed = True
            second = tmp_path / "second.md"
            second.write_bytes(b"other data")
            os.replace(second, source)
        return original(fd, n)

    monkeypatch.setattr("freehand.hybrid.artifacts.os.read", replace_ahead)
    with pytest.raises(artifacts.ArtifactChanged):
        artifacts.capture(tmp_path, source.name)
    monkeypatch.undo()
    source.unlink()
    with pytest.raises(artifacts.ArtifactError, match="unavailable"):
        artifacts.recheck(tmp_path, source.name, version=version)
