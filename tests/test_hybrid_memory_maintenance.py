"""Automatic memory maintenance tests with a synthetic verification, never raw transcripts."""
import json
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from freehand.hybrid import memory
from freehand.hybrid.memory import MemoryConflict, VaultMemory


pytestmark = pytest.mark.skipif(sys.platform not in ("linux", "darwin"), reason="requires POSIX note operations")


@pytest.fixture
def vault(tmp_path):
    folder = tmp_path / "vault"
    folder.mkdir()
    return VaultMemory(folder.resolve())


def note(body="Record the bound in units and cite the source."):
    return {"kind": "create", "category": "skill", "body": body, "source": "Verified representative task"}


def maintenance(vault, **kwargs):
    defaults = dict(enabled=True, trigger="verified_result", event_id="verified:one:1", task_id="one",
                    evidence=["task:one:revision:1"], candidates=[note()])
    return vault.maintain("alpha", **dict(defaults, **kwargs))


def test_opt_in_no_candidates_and_zero_budget_do_not_create_state(vault):
    for enabled in (False, None, 1, "true"):
        assert maintenance(vault, enabled=enabled)["status"] == "disabled"
    assert maintenance(vault, candidates=[])["status"] == "no_candidates"
    assert maintenance(vault, max_daily_writes=0)["status"] == "budget_exhausted"
    assert not list(vault.vault.iterdir())


def test_automatic_apply_has_source_receipt_and_no_provider_calls(vault):
    result = maintenance(vault)
    assert result["status"] == "applied" and result["writes"] == 1 and result["provider_calls"] == 0
    record = result["results"][0]
    applied = vault.read("alpha", record["note_id"])
    assert applied["version"] == record["version"] and applied["status"] == "verified"
    assert "task:one:revision:1" in applied["source"]
    review = vault.read_candidate("alpha", record["candidate_id"])
    assert review["reviewer"] == "verified memory maintenance" and review["status"] == "applied"
    assert review["evidence"] == ["task:one:revision:1"]
    replay = maintenance(vault, candidates=[note(), note()])
    assert replay["status"] == "replayed" and replay["writes"] == 0 and replay["results"] == result["results"]
    assert len(vault.history("alpha", applied["id"])) == 1
    with pytest.raises(MemoryConflict, match="different candidate bundle"):
        maintenance(vault, candidates=[note("Different text")])


def test_maintained_skill_update_is_versioned_and_respects_scope_and_status(vault):
    first = maintenance(vault, candidates=[dict(note(), applies_to="review only")])["results"][0]
    initial = vault.read("alpha", first["note_id"])
    alter = dict(note("Comparison passed the documented acceptance check."), kind="update", note_id=initial["id"],
                 expected_version=initial["version"])
    update = maintenance(vault, event_id="verified:one:2", evidence=["task:one:revision:2"], candidates=[alter])
    revised = vault.read("alpha", initial["id"])
    assert update["status"] == "applied" and revised["supersedes"] == initial["version"]
    assert revised["applies_to"] == "review only"
    removed = vault.rollback("alpha", initial["id"], expected_version=revised["version"], version=initial["version"],
                             source="human rollback")
    assert removed["body"] == initial["body"]
    stale = maintenance(vault, event_id="verified:one:3", evidence=["task:one:revision:3"], candidates=[alter])
    assert stale["status"] == "blocked" and stale["results"][0]["reason"] == "stale_base"
    disabled = vault.update("alpha", initial["id"], expected_version=removed["version"], body=initial["body"],
                            status="disabled", source="human disabled")
    attempted = maintenance(vault, event_id="verified:one:4", evidence=["task:one:revision:4"], max_daily_writes=8,
                            candidates=[dict(alter, expected_version=disabled["version"])])
    assert attempted["status"] == "blocked" and vault.list("alpha") == []


@pytest.mark.parametrize("overrides", [
    {"trigger": "runtime_output"},
    {"evidence": []},
    {"evidence": ["task:other:revision:1"]},
    {"evidence": ["task:one:revision:0"]},
    {"evidence": ["task:one:revision:1", "task:one:revision:2"]},
    {"evidence": ["task:one:revision:1", "raw-log:everything"]},
    {"candidates": [dict(note(), category="preference")]},
    {"candidates": [dict(note(), category="policy")]},
    {"candidates": [dict(note(), category="decision")]},
    {"candidates": [dict(note(), category="code")]},
    {"candidates": [dict(note(), status="confirmed")]},
    {"candidates": [dict(note(), raw_transcript="Uncurated data")]},
    {"candidates": [note("Password: dummy")]},
    {"max_daily_writes": 9},
])
def test_never_ingests_unverified_evidence_or_privileged_changes(vault, overrides):
    with pytest.raises(ValueError):
        maintenance(vault, **overrides)
    assert not list(vault.vault.iterdir())


def test_daily_count_survives_reopen_and_concurrent_events(vault):
    def send(i):
        reopen = VaultMemory(vault.vault)
        return maintenance(reopen, event_id=f"verified:{i}", max_daily_writes=2, candidates=[note(f"Useful {i}.")])

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(send, range(4)))
    assert sorted(r["status"] for r in results) == ["applied", "applied", "budget_exhausted", "budget_exhausted"]
    assert sum(r["writes"] for r in results) == 2
    assert len(vault.list("alpha")) == 2


def test_interrupted_reservation_never_repeats_side_effects(vault, monkeypatch):
    original = memory._maintenance_save
    counter = 0

    def fail_after_note(fd, state):
        nonlocal counter
        counter += 1
        if counter == 2:
            raise OSError("simulated process exit before result receipt")
        return original(fd, state)

    with monkeypatch.context() as m:
        m.setattr(memory, "_maintenance_save", fail_after_note)
        with pytest.raises(OSError):
            maintenance(vault)
    visible = vault.list("alpha")
    assert len(visible) == 1
    result = maintenance(vault)
    assert result["status"] == "replayed" and result["previous_status"] == "in_progress"
    assert len(vault.history("alpha", visible[0]["id"])) == 1


def test_expiry_is_bounded_and_cannot_recreate_a_deleted_note(vault, monkeypatch):
    monkeypatch.setattr(memory, "_now", lambda: "2026-12-01T01:00:00+00:00")
    initial = maintenance(vault)["results"][0]
    path = vault.vault / vault.read("alpha", initial["note_id"])["path"]
    path.unlink()
    monkeypatch.setattr(memory, "_now", lambda: "2026-12-08T01:00:00+00:00")
    assert maintenance(vault, event_id="latest", candidates=[note("Different retained lesson.")])["writes"] == 1
    assert maintenance(vault)["status"] == "blocked"
    assert not path.exists() and len(vault.list("alpha")) == 1
    path = vault.vault / vault.directory / "projects" / "alpha" / ".maintenance" / "receipt.json"
    assert len(json.loads(path.read_text())["entries"]) == 2
    monkeypatch.setattr(memory, "_now", lambda: "2026-12-07T01:00:00+00:00")
    assert maintenance(vault, event_id="clock-rollback")["reason"] == "clock_moved_back"


def test_other_project_has_independent_budget_and_no_cross_project_update(vault):
    n = maintenance(vault, candidates=[dict(note(), category="fact")], max_daily_writes=1)["results"][0]
    other = vault.maintain("beta", enabled=True, trigger="user_correction", event_id="verified:one:2", task_id="one",
                           evidence=["task:one:revision:2", "artifact:test@" + "c" * 64], max_daily_writes=1,
                           candidates=[dict(note(), kind="update", category="fact", note_id=n["note_id"],
                                            expected_version=n["version"])])
    assert other["status"] == "blocked"
    assert vault.list("beta") == []
    assert vault.read("alpha", n["note_id"])["version"] == n["version"]
