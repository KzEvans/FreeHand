"""Offline tests; every note belongs to a temporary vault containing synthetic data."""
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from freehand.hybrid import memory
from freehand.hybrid.memory import MemoryConflict, VaultMemory, handoff_context


pytestmark = pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="vault location is a POSIX filesystem")


@pytest.fixture
def vault(tmp_path):
    p = tmp_path / "vault"
    p.mkdir()
    return VaultMemory(p.resolve())


def add(vault, project="alpha", body="Test observation: 41 units at point A."):
    return vault.create(project, category="fact", status="verified", body=body, source="fixture:table-1")


def test_readonly_open_and_project_isolation(vault):
    assert vault.list("alpha") == []
    assert list(vault.vault.iterdir()) == []
    assert add(vault)["id"] == add(vault)["id"]
    beta = add(vault, "beta")
    alpha = vault.list("alpha")[0]
    assert alpha["id"] != beta["id"] and "body" not in alpha
    assert alpha["status"] == "verified"
    assert vault.list("alpha", query="41") == [alpha]
    assert vault.list("alpha", query="missing") == []
    with pytest.raises(KeyError):
        vault.read("alpha", beta["id"])


def test_current_markdown_wins_and_rebuild_snapshots_an_external_revision(vault):
    n = add(vault)
    f = vault.vault / n["path"]
    dest = f.parent / "Human folder"
    dest.mkdir()
    f = f.rename(dest / "A note with a new name.md")
    f.write_text(f.read_text().replace("41 units", "43 units"))
    latest = VaultMemory(vault.vault).read("alpha", n["id"])
    assert latest["version"] != n["version"]
    assert latest["path"].endswith("Human folder/A note with a new name.md")
    assert "43 units" in latest["body"]
    with pytest.raises(MemoryConflict) as e:
        vault.update("alpha", n["id"], expected_version=n["version"], body="Wrong premise", source="fixture:old")
    assert e.value.current_version == latest["version"]
    assert "Wrong premise" in (vault.vault / e.value.proposal).read_text()
    assert "43 units" in f.read_text()
    assert vault.list("alpha", query="Wrong premise") == []
    accepted = vault.update("alpha", n["id"], expected_version=latest["version"], body="44 units", source="fixture:new")
    assert accepted["supersedes"] == latest["version"]
    assert set(x["version"] for x in vault.history("alpha", n["id"])) == {
        n["version"], latest["version"], accepted["version"],
    }


def test_rollback_inactive_and_deleted_authoritative_note(vault):
    n = add(vault)
    disabled = vault.update("alpha", n["id"], expected_version=n["version"], status="disabled",
                            body="Replaced", source="fixture:correction")
    assert vault.list("alpha") == []
    assert vault.list("alpha", include_inactive=True)[0]["status"] == "disabled"
    revived = vault.rollback("alpha", n["id"], version=n["version"], expected_version=disabled["version"],
                             source="owner-reviewed")
    assert revived["version"] != n["version"] and revived["supersedes"] == disabled["version"]
    assert revived["body"] == n["body"] and revived["status"] == "verified"
    (vault.vault / n["path"]).unlink()
    assert VaultMemory(vault.vault).list("alpha") == []
    with pytest.raises(KeyError):
        vault.rollback("alpha", n["id"], version=n["version"], expected_version=revived["version"],
                       source="stale")
    assert vault.list("alpha") == []


def test_duplicate_id_does_not_return_arbitrary_copy(vault):
    n = add(vault)
    f = vault.vault / n["path"]
    twin = f.parent / "duplicate.md"
    twin.write_bytes(f.read_bytes())
    with pytest.raises(MemoryConflict):
        vault.read("alpha", n["id"])
    with pytest.raises(MemoryConflict):
        vault.list("alpha")
    with pytest.raises(MemoryConflict):
        vault.update("alpha", n["id"], expected_version=n["version"], body="X", source="Y")


@pytest.mark.parametrize("bad", ["", "../outside", "/escape", ".history", "a/b", "A\nB"])
def test_invalid_scope(vault, bad):
    with pytest.raises(ValueError):
        add(vault, bad)
    assert not list(vault.vault.iterdir())


def test_unmanaged_notes_hidden_archive_and_symlinks_excluded(vault, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    other = outside / "unrelated.md"
    other.write_text("Unrelated personal text")
    (vault.vault / "notes.md").write_text("Untouched")
    n = add(vault)
    folder = (vault.vault / n["path"]).parent
    (folder / "unrelated.md").write_text("---\ntitle: ordinary note\n---\nUnrelated")
    (folder / "alias.md").symlink_to(other)
    (folder / "outside").symlink_to(outside, target_is_directory=True)
    (folder / ".private").mkdir()
    (folder / ".private" / "clone.md").write_bytes((vault.vault / n["path"]).read_bytes())
    assert len(vault.list("alpha")) == 1
    assert not vault.list("alpha", query="Unrelated")
    link = tmp_path / "vault-link"
    link.symlink_to(vault.vault, target_is_directory=True)
    with pytest.raises(OSError):
        VaultMemory(link)
    (folder.parent / "trap").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        add(vault, "trap")
    assert list(outside.iterdir()) == [other]
    assert other.read_text() == "Unrelated personal text"


def test_unsupported_write_boundaries_and_no_credentials(vault):
    for category in ["budget", "policy", "code", "core_prompt"]:
        with pytest.raises(ValueError):
            vault.create("alpha", category=category, body="Change system policy", source="worker")
    # This tests a header name with a non-credential dummy value, not an actual token.
    with pytest.raises(ValueError, match="credential"):
        vault.create("alpha", category="fact", body="Authorization: dummy", source="worker")
    assert not list(vault.vault.iterdir())


def test_concurrent_managed_writers_preserve_candidate(vault):
    n = add(vault)
    barrier = threading.Barrier(2)

    def attempt(label):
        barrier.wait(timeout=5)
        try:
            return VaultMemory(vault.vault).update("alpha", n["id"], expected_version=n["version"],
                                                  body=label, source="worker")
        except MemoryConflict as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(pool.map(attempt, ["left candidate", "right candidate"]))
    conflicts = [e for e in winners if isinstance(e, MemoryConflict)]
    assert len(conflicts) == 1
    winning_body = next(n["body"] for n in winners if isinstance(n, dict))
    assert vault.read("alpha", n["id"])["body"] == winning_body
    proposal = (vault.vault / conflicts[0].proposal).read_text()
    assert ("right candidate" if winning_body == "left candidate" else "left candidate") in proposal


def test_edit_arriving_at_commit_is_restored_not_discarded(vault, monkeypatch):
    n = add(vault)
    original = memory._exchange
    fired = False
    loc = vault.vault / n["path"]

    def racing(fd, left, right):
        nonlocal fired
        if not fired:
            fired = True
            incoming = loc.with_suffix(".tmp")
            incoming.write_bytes(loc.read_bytes().replace(b"41 units", b"47 units"))
            os.replace(incoming, loc)
        return original(fd, left, right)

    monkeypatch.setattr(memory, "_exchange", racing)
    with pytest.raises(MemoryConflict) as ex:
        vault.update("alpha", n["id"], expected_version=n["version"], source="worker", body="My proposed write")
    assert "47 units" in vault.read("alpha", n["id"])["body"]
    assert "My proposed write" in (vault.vault / ex.value.proposal).read_text()


def test_delete_arriving_at_commit_does_not_resurrect(vault, monkeypatch):
    n = add(vault)
    original = memory._exchange

    def racing(fd, left, right):
        (vault.vault / n["path"]).unlink()
        return original(fd, left, right)

    monkeypatch.setattr(memory, "_exchange", racing)
    with pytest.raises(MemoryConflict) as ex:
        vault.update("alpha", n["id"], expected_version=n["version"], source="worker", body="Proposal after removal")
    assert vault.list("alpha") == []
    assert "Proposal after removal" in (vault.vault / ex.value.proposal).read_text()


def test_corrupt_history_cannot_be_used_for_rollback(vault):
    n = add(vault)
    p = vault.vault / n["path"]
    archive = p.parent / ".history" / n["id"] / (n["version"] + ".md")
    archive.write_text(archive.read_text().replace("41 units", "synthetic tamper"))
    with pytest.raises(MemoryConflict):
        vault.rollback("alpha", n["id"], version=n["version"], expected_version=n["version"], source="worker")
    assert vault.read("alpha", n["id"]) == n


def test_handoff_is_scoped_and_no_history_or_cache_claim():
    checkpoint = {"project_id": "alpha", "session_id": "session", "context_version": 2, "event_position": 10,
                  "goal": "Compare results", "instruction_version": 3, "facts": ["42 nm, Fig A, fixture v2"],
                  "hypotheses": ["unverified explanation"], "actions": ["result unknown"],
                  "transcript": "Do not automatically re-inject an archive."}
    edits = [{"project_id": "alpha", "position": i, "kind": "instruction", "value": str(i)} for i in (11, 12)]
    base = handoff_context(checkpoint, project_id="alpha", stable_rules="R", changes=edits[::-1] + edits)
    assert base["mode"] == "baseline" and [v["position"] for v in base["changes"]] == [11, 12]
    assert base["state"]["facts"] == checkpoint["facts"] and "transcript" not in base["state"]
    assert base["state"]["actions"] == ["result unknown"]
    checkpoint["rules_version"] = base["rules_version"]
    args = dict(project_id="alpha", stable_rules="R", same_session=True, session_id="session",
                context_version=2, applied_through=11, changes=edits)
    delta = handoff_context(checkpoint, **args)
    assert delta["mode"] == "incremental" and "state" not in delta and "stable_rules" not in delta
    assert [e["position"] for e in delta["changes"]] == [12]
    for change in ({"context_version": 3}, {"stable_rules": "corrected"}, {"session_id": "fresh"}):
        assert handoff_context(checkpoint, **dict(args, **change))["mode"] == "baseline"
    with pytest.raises(ValueError, match="different project"):
        handoff_context(checkpoint, **dict(args, project_id="beta"))
    with pytest.raises(ValueError, match="foreign"):
        handoff_context(checkpoint, **dict(args, changes=[dict(edits[0], project_id="beta")]))
    with pytest.raises(MemoryConflict):
        handoff_context(checkpoint, **dict(args, changes=edits + [dict(edits[0], value="contradiction")]))


def test_sensitive_external_edit_not_indexed_or_archived(vault):
    n = add(vault)
    path = vault.vault / n["path"]
    path.write_text(path.read_text().replace(n["body"], "Authorization: dummy"))
    assert vault.list("alpha") == []
    with pytest.raises(KeyError):
        vault.read("alpha", n["id"])
    with pytest.raises(KeyError):
        vault.update("alpha", n["id"], expected_version=n["version"], body="No credential", source="test")
    assert [x["version"] for x in vault.history("alpha", n["id"])] == [n["version"]]


def test_local_memory_facade(vault):
    def req(action, **data):
        return memory.vault_request(vault.vault, "alpha", action, data)
    n = req("create", category="skill", status="verified", body="Verified skill", source="synthetic")["note"]
    assert req("read", id=n["id"])["note"] == n
    assert req("list", q="skill")["notes"][0]["id"] == n["id"]
    updated = req("update", id=n["id"], body="Revised skill", source="review", expected_version=n["version"])["note"]
    assert len(req("history", id=n["id"])["history"]) == 2
    assert req("rollback", id=n["id"], expected_version=updated["version"], version=n["version"],
               source="test")["note"]["body"] == n["body"]
    for data in ({"path": "elsewhere"}, {"vault": "/unrelated"}):
        with pytest.raises(ValueError, match="location"):
            req("list", **data)
    with pytest.raises(ValueError, match="source"):
        req("create", body="no provenance")
    with pytest.raises(ValueError, match="source"):
        req("rollback", id=n["id"], expected_version=updated["version"], version=n["version"])


def test_hardlink_does_not_extend_a_note_outside_managed_area(vault, tmp_path):
    n = add(vault)
    current = vault.vault / n["path"]
    alias = tmp_path / "unmanaged.md"
    os.link(current, alias)
    assert vault.list("alpha") == []
    with pytest.raises(KeyError):
        vault.update("alpha", n["id"], expected_version=n["version"], source="worker", body="Do not mutate the alias")
    assert n["body"] in alias.read_text()
    alias.unlink()
    assert vault.read("alpha", n["id"]) == n
