"""Review tests use curated dummy source refs and a disposable vault."""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from freehand.hybrid import memory
from freehand.hybrid.memory import MemoryConflict, VaultMemory, vault_request


pytestmark = pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="requires POSIX note operations")


@pytest.fixture
def vault(tmp_path):
    path = tmp_path / "vault"
    path.mkdir()
    return VaultMemory(path.resolve())


def stage(vault, project="alpha", **kw):
    args = dict(kind="create", category="skill", body="Use a bounded source audit.", source="test conclusion",
                evidence=["task:verified-example", "artifact:table-1"], reason="Accepted verification process")
    return vault.stage_candidate(project, **dict(args, **kw))


def stage_update(vault, existing, **kw):
    args = dict(kind="update", body="New finding from Table 2.", source="explicit state lineage",
                evidence=["artifact:table-2"], note_id=existing["id"], expected_version=existing["version"])
    return vault.stage_candidate("alpha", **dict(args, **kw))


def apply(vault, candidate, **kw):
    args = dict(expected_digest=candidate["digest"], reviewer="local owner")
    return vault.apply_candidate("alpha", candidate["id"], **dict(args, **kw))


def reject(vault, candidate):
    return vault.reject_candidate("alpha", candidate["id"], expected_digest=candidate["digest"], reviewer="local owner")


def test_staging_is_deterministic_project_scoped_and_invisible_to_recall(vault):
    n = stage(vault)
    assert stage(vault, evidence=["artifact:table-1", "task:verified-example", "artifact:table-1"]) == n
    assert stage(vault, body="Different recommendation.")["digest"] != n["digest"]
    assert stage(vault, "beta")["digest"] != n["digest"]
    assert n["status"] == "pending" and n["proposed_status"] == "proposed"
    assert n["base_version"] is None and n["id"] == n["digest"]
    assert vault.read_candidate("alpha", n["id"]) == n
    assert all("body" not in x for x in vault.list_candidates("alpha"))
    assert vault.list("alpha") == []
    assert not list(vault.vault.rglob("*.md"))
    with pytest.raises(KeyError):
        vault.read_candidate("beta", n["id"])
    with pytest.raises(KeyError):
        vault.apply_candidate("gamma", n["id"], expected_digest=n["digest"], reviewer="local owner")


def test_only_reviewed_digest_is_applied_and_receipt_is_idempotent(vault):
    n = stage(vault, status="verified")
    with pytest.raises((ValueError, MemoryConflict)):
        apply(vault, n, expected_digest="0" * 64)
    with pytest.raises(ValueError):
        apply(vault, n, reviewer="")
    assert vault.list("alpha") == []
    result = apply(vault, n)
    assert result["note"]["body"] == n["body"]
    assert result["note"]["id"] == n["note_id"]
    assert result["note"]["status"] == "verified"
    assert "artifact:table-1" in result["note"]["source"]
    assert result["candidate"]["result_version"] == result["note"]["version"]
    assert result["candidate"]["status"] == "applied"
    assert apply(vault, n, reviewer="Another caller") == result
    assert len(vault.history("alpha", result["note"]["id"])) == 1
    with pytest.raises(MemoryConflict):
        reject(vault, n)
    path = vault.vault / result["note"]["path"]
    path.unlink()
    assert apply(vault, n)["note"] is None
    assert vault.list("alpha") == []


def test_rejection_never_saves_active_memory(vault):
    n = stage(vault)
    assert reject(vault, n)["status"] == "rejected"
    assert reject(vault, n)["reviewer"] == "local owner"
    with pytest.raises(MemoryConflict):
        apply(vault, n)
    assert vault.list("alpha") == []


def test_stale_or_deleted_expected_base_is_not_replaced(vault):
    initial = vault.create("alpha", category="fact", body="Observed value A", source="fixture", status="verified")
    n = stage_update(vault, initial)
    path = vault.vault / initial["path"]
    path.write_text(path.read_text().replace("Observed value A", "Manually corrected"))
    with pytest.raises(MemoryConflict, match="base changed") as exc:
        apply(vault, n)
    assert exc.value.current_version == vault.read("alpha", initial["id"])["version"]
    assert n == vault.read_candidate("alpha", n["id"])
    with pytest.raises(MemoryConflict):
        stage_update(vault, initial)
    assert "Manually corrected" in path.read_text()
    path.unlink()
    with pytest.raises(MemoryConflict, match="base changed"):
        apply(vault, n)
    assert vault.list("alpha") == []


def test_reviewed_update_can_be_rolled_back_to_exact_test_base(vault):
    initial = vault.create("alpha", category="fact", body="Keep provenance", source="fixture", status="verified")
    n = stage_update(vault, initial, status="confirmed")
    assert n["base_version"] == initial["version"]
    assert vault.read("alpha", initial["id"])["body"] == "Keep provenance"
    note = apply(vault, n)["note"]
    assert note["id"] == initial["id"] and note["supersedes"] == initial["version"]
    assert note["status"] == "confirmed"
    restored = vault.rollback("alpha", initial["id"], version=initial["version"], expected_version=note["version"],
                              source="explicit review rollback")
    assert restored["body"] == initial["body"] and restored["status"] == "verified"
    assert apply(vault, n)["note"] is None
    assert vault.read("alpha", initial["id"]) == restored


def test_closed_receipts_bounded_but_pending_and_note_history_retained(vault, monkeypatch):
    monkeypatch.setattr(memory, "_REVIEW_PENDING", 2)
    monkeypatch.setattr(memory, "_REVIEW_CLOSED", 1)
    leave = stage(vault, body="Pending, do not prune me.")
    first = stage(vault)
    assert stage(vault) == first
    with pytest.raises(ValueError, match="full"):
        stage(vault, body="Cannot exceed pending cap.")
    applied = apply(vault, first)["note"]
    second = stage(vault, body="Final and rejected")
    reject(vault, second)
    assert {row["id"] for row in vault.list_candidates("alpha")} == {leave["id"], second["id"]}
    assert vault.history("alpha", applied["id"])[0]["version"] == applied["version"]
    (vault.vault / applied["path"]).unlink()
    assert stage(vault)["id"] == first["id"]
    with pytest.raises(MemoryConflict, match="previously removed"):
        apply(vault, first)
    assert vault.list("alpha") == []


def test_crash_between_note_and_receipt_verifies_without_repeating(vault, monkeypatch):
    n = stage(vault)
    with monkeypatch.context() as m:
        def fail(*args):
            raise OSError("simulated crash before publishing receipt")

        m.setattr(memory, "_close_review", fail)
        with pytest.raises(OSError):
            apply(vault, n)
    visible = vault.read("alpha", n["note_id"])
    pending = vault.read_candidate("alpha", n["id"])
    assert pending["status"] == "publishing"
    assert pending["result_version"] == visible["version"]
    with pytest.raises(MemoryConflict, match="visible"):
        reject(vault, n)
    result = apply(vault, n)
    assert result["note"] == visible and result["candidate"]["status"] == "applied"
    assert len(vault.history("alpha", n["note_id"])) == 1


def test_ambiguous_attempt_never_republishes_and_can_be_dismissed(vault, monkeypatch):
    n = stage(vault)
    original = memory._publish_new
    with monkeypatch.context() as m:
        def fail(fd, name, data):
            if name == n["note_id"] + ".md":
                raise OSError("simulated crash during note publication")
            return original(fd, name, data)

        m.setattr(memory, "_publish_new", fail)
        with pytest.raises(OSError):
            apply(vault, n)
    assert vault.read_candidate("alpha", n["id"])["status"] == "publishing"
    assert vault.history("alpha", n["note_id"]) == []
    with pytest.raises(MemoryConflict, match="uncertain"):
        apply(vault, n)
    assert reject(vault, n)["status"] == "dismissed"
    assert vault.list("alpha") == []


def test_concurrent_approvals_only_create_one_revision(vault):
    n = stage(vault)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: apply(vault, n), range(2)))
    assert results[0] == results[1]
    assert len(vault.list("alpha")) == 1 and len(vault.history("alpha", n["note_id"])) == 1


def test_candidates_with_tampered_payloads_do_not_apply(vault):
    n = stage(vault)
    path = Path(vault.vault, vault.directory, "projects", "alpha", ".review", n["id"] + ".json")
    stored = json.loads(path.read_bytes())
    stored["payload"]["body"] = "Changed after preview"
    path.write_text(json.dumps(stored))
    with pytest.raises(MemoryConflict, match="integrity"):
        apply(vault, n)
    assert vault.list("alpha") == []


@pytest.mark.parametrize("kw", [
    {"category": "code"}, {"category": "core_prompt"}, {"category": "budget"}, {"evidence": []}, {"evidence": "text"},
    {"source": " "}, {"body": "Authorization: dummy"}, {"evidence": ["Password: dummy"]},
    {"note_id": "f" * 32}, {"expected_version": "a" * 64}, {"body": "x" * 16001},
])
def test_rejects_unsafe_or_unproven_inputs_without_creating_review_folder(vault, kw):
    with pytest.raises(ValueError):
        stage(vault, **kw)
    assert not list(vault.vault.iterdir())


def test_vault_request_has_scoped_candidate_api(vault):
    def req(action, **data):
        return vault_request(vault.vault, "alpha", action, data)

    assert req("candidate-list") == {"candidates": []}
    n = req("candidate-stage", kind="create", category="fact", body="Verified report", source="fixture",
            evidence=["table 2"])["candidate"]
    assert req("candidate-read", candidate_id=n["id"])["candidate"] == n
    assert req("candidate-list")["candidates"][0]["digest"] == n["digest"]
    result = req("candidate-apply", candidate_id=n["id"], expected_digest=n["digest"], reviewer="test")
    assert result["note"]["body"] == "Verified report"
