"""Offline state-machine tests; no provider, browser, account, or paid service is contacted."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from freehand.hybrid.state import StateError, Store


@pytest.fixture
def s(tmp_path):
    with Store(tmp_path / "hybrid.sqlite") as state:
        yield state


def setup_task(s, project="p", task="t"):
    p = s.create_project(project, project_id=project)
    return s.create_task(p["id"], task, task_id=task)


def start(s):
    setup_task(s)
    return s.start_attempt("t", "claude", model="opus", session_id="explicit", attempt_id="a")


def test_project_map_is_scoped_stable_and_acyclic(s):
    setup_task(s)
    setup_task(s, "q", "other")
    sub = s.create_task("p", "child", parent_id="t", task_id="c", role="research")
    assert sub == s.create_task("p", "child", parent_id="t", task_id="c", role="research")
    assert s.board("p")["dependencies"] == []
    with pytest.raises(StateError):
        s.create_task("q", "child", parent_id="t")
    with pytest.raises(StateError):
        s.add_dependency("t", "other")
    s.add_dependency("t", "c")
    with pytest.raises(StateError):
        s.add_dependency("c", "t")
    with pytest.raises(StateError):
        s.start_attempt("t", "native")
    run = s.start_attempt("c", "native")
    s.apply_event(run["id"], "done", "finished")
    with pytest.raises(StateError):
        s.start_attempt("t", "native")  # provider exit is not acceptance
    s.verify("c", {"test": "offline suite #1"})
    s.start_attempt("t", "native")
    board = s.board("p")
    assert board["dependencies"] == [{"task_id": "t", "depends_on": "c"}]
    assert {t["id"] for t in board["tasks"]} == {"t", "c"}
    assert len(board["attempts"]) == 2


def test_replay_reordering_and_late_events(s):
    start(s)
    s.apply_event("a", "5", "progress", {"value": 80}, seq=5)
    assert not s.apply_event("a", "2", "progress", {"value": 20}, seq=2)["applied"]
    assert not s.apply_event("a", "5", "progress", {"value": 80}, seq=5)["applied"]
    with pytest.raises(StateError):
        s.apply_event("a", "5", "progress", {"value": 10}, seq=5)
    s.apply_event("a", "4", "decision", {"ref": "paper p.4"}, seq=4)
    s.apply_event("a", "done", "finished", seq=6)
    assert s.get_task("t")["status"] == "partial"
    s.start_attempt("t", "other", attempt_id="b")
    assert not s.apply_event("a", "late", "finished", {"text": "old"}, seq=7)["applied"]
    assert s.get_task("t")["status"] == "running"
    assert s.get_task("t")["active_attempt"] == "b"
    assert [e["event_id"] for e in s.timeline("p", important_only=True)].count("4") == 1
    assert not [e for e in s.timeline("p", important_only=True) if e["kind"] == "progress"]


def test_terminal_before_a_previously_seen_progress_is_not_lost(s):
    start(s)
    s.apply_event("a", "progress", "progress", seq=99)
    assert s.apply_event("a", "terminal", "finished", seq=98)["applied"]
    assert s.get_task("t")["status"] == "partial"
    assert not s.apply_event("a", "spurious", "progress", seq=100)["applied"]


def test_cancellation_propagates_and_revisions_supersede(s):
    start(s)
    c = s.create_task("p", "child", parent_id="t")
    live = s.start_attempt(c["id"], "native")
    assert set(s.cancel("t")) == {"a", live["id"]}
    assert s.get_task("t")["status"] == "cancel_requested"
    s.revise("t", "Return an outline, not slides", expected_revision=1)
    with pytest.raises(StateError):
        s.start_attempt("t", "native")
    s.apply_event("a", "halt", "cancelled")
    assert s.get_task("t")["status"] == "queued"
    s.apply_event(live["id"], "halt", "cancelled")
    assert s.get_task(c["id"])["status"] == "cancelled"
    b = s.start_attempt("t", "native")
    assert b["revision"] == 2
    with pytest.raises(StateError):
        s.checkpoint("a", {"source": "stale"}, expected_revision=1)


def test_one_winner_on_concurrent_claim(tmp_path):
    path = tmp_path / "concurrent.sqlite"
    with Store(path) as s:
        setup_task(s)

    def claim(_):
        with Store(path) as s:
            try:
                return s.start_attempt("t", "claude")["id"]
            except StateError:
                return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claim, range(4)))
    assert sum(r is not None for r in results) == 1


def test_checkpoint_context_and_read_retention_are_scoped(s):
    start(s)
    s.post_message("p", "user", "Measured 223 µm at initiation; see p.8", task_id="t")
    s.post_message("p", "user", "unrelated project chat")
    s.save_read("a", "doi:paper", "sha-1", "p.8")
    assert not s.read_needed("a", "doi:paper", "sha-1", "p.8")
    assert s.read_needed("a", "doi:paper", "sha-2", "p.8")
    assert s.read_needed("a", "doi:paper", "sha-1", "p.7")
    assert s.read_needed("a", "doi:paper", "sha-1", "p.8", scope="another-profile")
    plan = s.prepare_context("a", identity="Asuka")
    assert plan["baseline"]["identity"] == "Asuka"
    assert not any(e["payload"].get("text") == "unrelated project chat" for e in plan["events"])
    s.ack_context(plan)
    with pytest.raises(StateError):
        s.ack_context(plan)
    out = s.prepare_context("a")
    assert "baseline" not in out and not out["events"]
    s.checkpoint("a", {"evidence": [{"page": 8, "value": 223, "unit": "µm"}]}, cursor=plan["cursor"])
    s.invalidate_context("a")
    assert s.read_needed("a", "doi:paper", "sha-1", "p.8")
    with pytest.raises(StateError):
        s.ack_context(out)
    base = s.prepare_context("a")["baseline"]
    assert base["checkpoint"]["state"]["evidence"][0]["value"] == 223


def test_checkpoint_rolls_back_on_failure(s):
    start(s)
    first = s.checkpoint("a", {"ok": True})
    s._db.execute("CREATE TEMP TRIGGER fail_checkpoint BEFORE INSERT ON events WHEN NEW.kind='checkpoint' "
                  "BEGIN SELECT RAISE(ABORT,'interrupted'); END")
    with pytest.raises(sqlite3.IntegrityError):
        s.checkpoint("a", {"new": True})
    assert s.latest_checkpoint("t")["id"] == first["id"]


def test_superseded_instruction_is_not_new_baseline_and_sessions_cannot_cross_tasks(s):
    start(s)
    s.apply_event("a", "old", "finished")
    s.revise("t", "7 wt% PEG, not 48 wt%")
    s.revise("t", "Report and talk outline, keeping both distinct")
    s.start_attempt("t", "native", attempt_id="b", session_id="b-session")
    ctx = s.prepare_context("b")
    assert ctx["baseline"]["instruction"].startswith("Report")
    assert len([e for e in ctx["events"] if e["kind"] == "instruction"]) == 1
    s.create_task("p", "another", task_id="other")
    with pytest.raises(StateError):
        s.start_attempt("other", "native", session_id="b-session")
    assert s.get_task("other")["status"] == "queued"


def test_unknown_actions_survive_restart_and_cannot_be_replayed(tmp_path):
    db = tmp_path / "actions.sqlite"
    with Store(db) as s:
        start(s)
        assert s.begin_action("a", "submit-42", "apply stated local change")["should_execute"]
        assert not s.begin_action("a", "submit-42", "apply stated local change")["should_execute"]
    with Store(db) as s:
        assert len(s.recovery()["attempts"]) == len(s.recovery()["actions"]) == 1
        assert s.reconcile_action("t", "submit-42", "unknown", "No receipt")["state"] == "unknown"
        s.apply_event("a", "done", "finished")
        with pytest.raises(StateError):
            s.start_attempt("t", "native")
        with pytest.raises(StateError):
            s.verify("t", "Exit status 0")
        s.reconcile_action("t", "submit-42", "confirmed", "Read back installed version")
        assert s.verify("t", "Verified target")["status"] == "verified"


def test_worker_reports_untracked_unknown_side_effect(s):
    start(s)
    s.apply_event("a", "disconnected", "action_unknown", {"action_id": "install", "reason": "lost echo"})
    s.apply_event("a", "done", "error")
    assert s.unresolved_actions("t")[0]["action_id"] == "install"
    with pytest.raises(StateError):
        s.start_attempt("t", "native")


def test_quota_block_and_retry_keep_node(s):
    start(s)
    first = s.apply_event("a", "blocked", "blocked", {"status": "quota_limited", "reset": None})
    assert first["applied"] and s.get_task("t")["status"] == "quota_limited"
    s.start_attempt("t", "claude", model="opus", attempt_id="b")
    assert [r["id"] for r in s.attempts("t")] == ["a", "b"]
    assert len(s.board("p")["tasks"]) == 1


def test_recent_timeline_pages_forward_and_back(s):
    start(s)
    values = [s.post_message("p", "user", f"note {i}", task_id="t") for i in range(7)]
    s.post_message("p", "user", "project note")
    s.apply_event("a", "noise", "progress")
    args = {"limit": 3, "task_id": "t", "important_only": True}
    assert [e["cursor"] for e in s.timeline_tail("p", **args)] == values[-3:]
    assert [e["cursor"] for e in s.timeline("p", after=values[3], **args)] == values[-3:]


def test_role_templates_are_versioned_and_attempts_pin_the_snapshot(s):
    setup_task(s)
    setup_task(s, "q", "other")
    assert s.recovery()["attempts"] == []
    role = s.create_role("p", "Reviewer", quality="Source and units", preferred_model="opus")
    with pytest.raises(StateError):
        s.assign_role("other", role["id"])
    s.assign_role("t", role["id"])
    run = s.start_attempt("t", "claude", model="opus")
    assert s.attempt_role(run["id"])["version"] == 1
    s.update_role(role["id"], expected_version=1, name="Reviewer 2", quality="Source and exact units")
    assert s.get_task("t")["role"] == "Reviewer 2"
    assert s.attempt_role(run["id"])["name"] == "Reviewer"
    assert s.board("p")["attempts"][0]["role_version"] == 1
    with pytest.raises(StateError):
        s.update_role(role["id"], expected_version=1, quality="Stale edit")
    with pytest.raises(StateError):
        s.assign_role("t", None)
    s.apply_event(run["id"], "done", "finished")
    s.verify("t", "Independently checked source and units")
    assert not s.get_role(role["id"])["archived"]
    s.archive_role(role["id"])
    assert not s.list_roles("p")
    assert s.list_roles("p", include_archived=True)[0]["archived"]


def test_temporary_role_is_scoped_archived_and_can_be_promoted(s):
    setup_task(s)
    s.create_task("p", "another", task_id="other")
    role = s.create_role("p", "PPT outline", kind="temporary", task_id="t")
    assert s.get_task("t")["role_id"] == role["id"]
    with pytest.raises(StateError):
        s.assign_role("other", role["id"])
    assert s.recovery()["attempts"] == []
    assert s.cancel("t") == []
    assert s.get_role(role["id"])["archived"]
    template = s.promote_role(role["id"], name="PPT template")
    assert template["kind"] == "fixed" and template["task_id"] is None
    assert s.assign_role("other", template["id"])["role_id"] == template["id"]
    before = s.get_task("other")
    assert s.set_priority("other", 8, expected_version=before["version"])["priority"] == 8
    with pytest.raises(StateError):
        s.set_priority("other", 1, expected_version=before["version"])


def test_confirmed_stopped_worker_is_not_replayed_and_uncertain_effects_still_gate_retry(tmp_path):
    db = tmp_path / "recovery.sqlite"
    with Store(db) as s:
        start(s)
    with Store(db) as s:
        assert [r["id"] for r in s.recovery()["attempts"]] == ["a"]
        with pytest.raises(StateError):
            s.reconcile_stopped("a", outcome="failed", evidence="", effects_known=False)
        args = {"outcome": "partial", "evidence": "Checked that process no longer exists", "effects_known": False}
        assert s.reconcile_stopped("a", **args)["status"] == "partial"
        assert s.reconcile_stopped("a", **args)["status"] == "partial"
        assert not s.recovery()["attempts"]
        waiting = s.unresolved_actions("t")
        assert len(waiting) == 1 and waiting[0]["state"] == "unknown"
        with pytest.raises(StateError):
            s.start_attempt("t", "native")
        with pytest.raises(StateError):
            s.verify("t", "Worker stopped")
        s.reconcile_action("t", waiting[0]["action_id"], "not_applied", "Independent target readback")
        assert s.start_attempt("t", "native")["id"] != "a"
