import json
import threading
import time

import pytest

from freehand.hybrid.planner import decode_proposal
from freehand.hybrid.service import Service


def make_workbench(tmp_path, monkeypatch, nodes, *, quota=20, result=None):
    now = time.time()
    config = tmp_path / "local.json"
    config.write_text(json.dumps({"runtimes": {"claude": {
        "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
        "quota_pool": "shared", "quota_unit": "requests", "model": "claude-fixture", "models": ["claude-fixture"],
        "observations": [{"window": "default", "remaining": quota, "observed_at": now - 1, "valid_until": now + 90,
                          "source": "offline-fixture"}]
    }}}))
    calls = []

    def external(runtime, prompt, **options):
        calls.append(prompt)
        assert runtime == "claude" and options["proposal_only"] is True
        assert options["resume_id"] is None and options["fast"] is False
        yield {"kind": "started"}
        if "Draft a plan for human review" in prompt:
            yield {"kind": "completed", "text": result or json.dumps({"title": "Plan to review", "nodes": nodes})}
        else:
            yield {"kind": "completed", "text": "Offline result, review required."}

    monkeypatch.setattr("freehand.hybrid.runtime.run_external", external)
    app = Service(tmp_path, tmp_path / "db/state.sqlite", config)
    project = app.post("projects", {"name": "Fixture"})["project"]["id"]
    return app, project, calls


def board(app, project):
    deadline = time.monotonic() + 5
    while app.busy() and time.monotonic() < deadline:
        time.sleep(.01)
    assert not app.busy()
    return app.get("board", {"project_id": project})


def node(i, *, deps=(), mode="text", priority=40):
    return {"id": i, "title": i, "instruction": "Give a textual " + i,
            "mode": mode, "role_id": None, "depends_on": list(deps), "priority": priority}


def approve(app, plan, endpoint="plan-review", **extra):
    return app.post(endpoint, {"project_id": plan["project_id"], "plan_id": plan["id"],
                               "decision": "approved", "revision": plan["revision"], "digest": plan["digest"], **extra})


def test_planner_and_dependency_dispatch(tmp_path, monkeypatch):
    app, project, calls = make_workbench(tmp_path, monkeypatch, [
        node("summary", deps=("analysis",), priority=99), node("analysis"), node("manual", mode="manual"),
    ])
    app.post("bot", {"project_id": project, "text": "Test our research workflow offline"})
    plan, = board(app, project)["plans"]
    assert plan["status"] == "pending" and len(calls) == 1
    assert len(board(app, project)["tasks"]) == 1  # Viewing a proposal is inert.
    with pytest.raises(ValueError, match="authorize"):
        approve(app, plan, "plan-presented")
    with pytest.raises(ValueError):
        approve(app, plan, digest="0" * 64)
    reviewed = approve(app, plan)["plan"]
    replay = approve(app, plan)["plan"]
    assert replay["task_ids"] == reviewed["task_ids"]
    ids = reviewed["task_ids"]
    status = {task["id"]: task["status"] for task in board(app, project)["tasks"]}
    assert status[ids["summary"]] == status[ids["manual"]] == "queued"
    assert status[ids["analysis"]] == "partial"
    assert len(calls) == 2
    with pytest.raises(ValueError, match="tool-free"):
        app.post("run", {"task_id": ids["summary"], "runtime": "native"})
    app.post("verify", {"task_id": ids["analysis"], "evidence": "Checked against fixture", "revision": 1})
    status = {task["id"]: task["status"] for task in board(app, project)["tasks"]}
    assert status[ids["summary"]] == "partial"
    assert status[ids["manual"]] == "queued"
    assert len(calls) == 3 and "Offline result, review required." in calls[-1]
    app.close()


def test_direct_waits_for_display_receipt_and_replay_is_inert(tmp_path, monkeypatch):
    app, project, calls = make_workbench(tmp_path, monkeypatch, [node("draft")])
    app.post("bot", {"project_id": project, "text": "Draft my outline", "direct": True})
    plan, = board(app, project)["plans"]
    assert len(calls) == 1
    with pytest.raises(ValueError):
        approve(app, plan, "plan-presented", revision=99)
    gate = threading.Barrier(3)

    def present():
        gate.wait()
        return approve(app, plan, "plan-presented")["plan"]["status"]

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as thread_pool:
        f1, f2 = thread_pool.submit(present), thread_pool.submit(present)
        gate.wait()
        assert f1.result() == f2.result() == "approved"
    assert len(board(app, project)["attempts"]) == 2
    assert len(calls) == 2


def test_quota_holds_without_switching_provider_or_repeating(tmp_path, monkeypatch):
    app, project, calls = make_workbench(tmp_path, monkeypatch, [node("draft")], quota=1)
    app.post("bot", {"project_id": project, "text": "Plan with a single request available"})
    plan, = board(app, project)["plans"]
    r = approve(app, plan)
    tid = r["plan"]["task_ids"]["draft"]
    assert [h["task_id"] for h in r["dispatch"]["held"]] == [tid]
    tasks = board(app, project)["tasks"]
    assert next(t for t in tasks if t["id"] == tid)["status"] == "quota_limited"
    for _ in range(2):
        app.post("plan-dispatch", {"project_id": project, "plan_id": plan["id"]})
    assert len(calls) == 1


def test_bad_plans_never_create_worker_tasks(tmp_path, monkeypatch):
    app, project, calls = make_workbench(tmp_path, monkeypatch, [node("self", deps=("self",))])
    result = app.post("bot", {"project_id": project, "text": "Malformed plan"})
    snapshot = board(app, project)
    assert not snapshot["plans"] and len(snapshot["tasks"]) == 1
    assert snapshot["tasks"][0]["status"] == "failed" and len(calls) == 1
    with pytest.raises(ValueError, match="planning"):
        app.post("run", {"task_id": result["task"]["id"]})


@pytest.mark.parametrize("bad", [
    '{"title":"x","title":"y","nodes":[]}',
    '{"title":"x","nodes":[{"id":"a","mode":"auto-shell"}]}',
    '```json\n{"title":"x","nodes":[]}\n```',
    '{"title":"x","nodes":[],"fast":true}',
])
def test_model_proposal_allows_only_bounded_inert_schema(bad):
    with pytest.raises(ValueError):
        decode_proposal(bad)


def test_explicit_same_session_sends_new_task_context_only_after_prior_ack(tmp_path, monkeypatch):
    from freehand.hybrid.state import Store

    now = time.time()
    config = tmp_path / "local.json"
    config.write_text(json.dumps({"runtimes": {"native": {
        "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
        "quota_pool": "shared", "quota_unit": "requests", "model": "fixture", "models": ["fixture"],
        "observations": [{"window": "default", "remaining": 20, "observed_at": now - 1, "valid_until": now + 90,
                          "source": "offline-fixture"}]
    }}}))
    calls = []

    def stream(prompt, **options):
        calls.append((prompt, options["resume_id"]))
        yield {"kind": "started"}
        yield {"kind": "session", "session_id": "native-fixture"}
        if len(calls) < 3:
            yield {"kind": "completed", "text": "result"}

    monkeypatch.setattr("freehand.hybrid.service._native_stream", stream)
    app = Service(tmp_path, tmp_path / "db/state.sqlite", config)
    project = app.post("projects", {"name": "Same session"})["project"]["id"]
    task = app.post("tasks", {"project_id": project, "title": "Current work"})["task"]["id"]
    unrelated = app.post("tasks", {"project_id": project, "title": "Other work"})["task"]["id"]
    app.post("message", {"project_id": project, "task_id": unrelated, "text": "Unrelated task data"})
    app.post("message", {"project_id": project, "task_id": task, "text": "Initial material version v1"})
    app.post("run", {"task_id": task, "runtime": "native"})
    board(app, project)
    app.post("message", {"project_id": project, "task_id": task, "text": "Use corrected material version v2"})
    app.post("run", {"task_id": task, "runtime": "native", "resume": True})
    board(app, project)
    app.post("message", {"project_id": project, "task_id": task, "text": "Third turn ambiguous"})
    third = app.post("run", {"task_id": task, "runtime": "native", "resume": True})["attempt"]["id"]
    board(app, project)
    assert calls[0][1] is None and calls[1][1] == calls[2][1] == "native-fixture"
    assert "version v1" in calls[0][0] and "version v1" not in calls[1][0]
    assert "version v2" in calls[1][0] and "version v2" not in calls[2][0]
    assert all("Unrelated task data" not in call[0] for call in calls)
    with Store(app.database) as store, store._tx() as db:
        assert db.execute("SELECT COUNT(*) FROM injections").fetchone()[0] == 2
        assert db.execute("SELECT cursor FROM injections WHERE attempt_id=?", (third,)).fetchone() is None
    with pytest.raises(ValueError, match="matching prior session"):
        app.post("run", {"task_id": task, "runtime": "native", "resume": True})


def test_memory_staging_is_explicit_project_scoped_and_versioned(tmp_path):
    from freehand.hybrid.state import Store

    config = tmp_path / "local.json"
    vault = tmp_path / "fixture-vault"
    vault.mkdir()
    config.write_text(json.dumps({"obsidian_vault": str(vault)}))
    app = Service(tmp_path, tmp_path / "db/state.sqlite", config)
    project = app.post("projects", {"name": "Source"})["project"]["id"]
    other = app.post("projects", {"name": "Other"})["project"]["id"]
    task = app.post("tasks", {"project_id": project, "title": "Checked evidence"})["task"]["id"]
    params = {"project_id": project, "task_id": task, "text": "Observed only in the fixture.", "category": "fact"}
    with pytest.raises(ValueError, match="verified"):
        app.post("memory-candidate-stage", params)
    with Store(app.database) as store:
        attempt = store.start_attempt(task, "offline-test")
        store.apply_event(attempt["id"], "result", "finished", {"text": "fixture"}, seq=1)
        store.verify(task, "synthetic evidence", expected_revision=1)
    with pytest.raises(ValueError, match="project"):
        app.post("memory-candidate-stage", {**params, "project_id": other})
    candidate = app.post("memory-candidate-stage", params)["candidate"]
    assert candidate["status"] == "pending"
    assert app.get("memory", {"project_id": project})["notes"] == []
    with pytest.raises(ValueError):
        app.post("memory-candidate-apply", {
            "project_id": project, "candidate_id": candidate["id"], "expected_digest": "0" * 64,
            "reviewer": "Fixture reviewer",
        })
    applied = app.post("memory-candidate-apply", {
        "project_id": project, "candidate_id": candidate["id"], "expected_digest": candidate["digest"],
        "reviewer": "Fixture reviewer",
    })
    assert applied["candidate"]["status"] == "applied"
    assert len(app.get("memory", {"project_id": project})["notes"]) == 1


def test_follow_up_uses_only_verified_evidence_from_selected_plan(tmp_path, monkeypatch):
    app, project, calls = make_workbench(tmp_path, monkeypatch, [
        node("analysis"), node("draft", deps=("analysis",)),
    ])
    other = app.post("projects", {"name": "Other isolated project"})["project"]["id"]
    app.post("bot", {"project_id": project, "text": "Research question, old conversation transcript"})
    plan, = board(app, project)["plans"]
    approved = approve(app, plan)["plan"]
    board(app, project)
    app.post("verify", {"task_id": approved["task_ids"]["analysis"], "evidence": "Verified", "revision": 1})
    board(app, project)
    with pytest.raises(ValueError, match="this project"):
        app.post("bot", {"project_id": other, "text": "Follow up from the wrong project", "prior_plan_id": plan["id"]})
    assert board(app, other)["tasks"] == []
    app.post("bot", {"project_id": project, "text": "Refine the outline", "prior_plan_id": plan["id"]})
    board(app, project)
    follow = calls[-1]
    assert "Research question, old conversation transcript" not in follow
    assert follow.count("Offline result, review required.") == 1
    packet = json.loads(follow.split("\n")[-1])
    assert any(t["title"] == "draft" and t["status"] == "partial"
               for t in packet["approved_prior_task_state"]["tasks"])


def test_concurrency_is_bounded_and_dependencies_do_not_bypass_review(tmp_path, monkeypatch):
    app, project, _ = make_workbench(tmp_path, monkeypatch, [
        node("alpha"), node("beta"), node("gamma", deps=("alpha",), priority=99),
    ])
    config = json.loads(app.config_path.read_text())
    config["max_plan_workers"] = 2
    app.config_path.write_text(json.dumps(config))
    all_active = threading.Barrier(3)
    release = threading.Event()

    def external(runtime, prompt, **options):
        assert options["proposal_only"] is True
        yield {"kind": "started"}
        if "Draft a plan for human review" in prompt:
            yield {"kind": "completed", "text": json.dumps({"title": "Concurrent plan", "nodes": [
                node("alpha"), node("beta"), node("gamma", deps=("alpha",), priority=99),
            ]})}
        else:
            assert "gamma" not in prompt
            all_active.wait(timeout=3)
            assert release.wait(timeout=3)
            yield {"kind": "completed", "text": "Review before continuing."}

    monkeypatch.setattr("freehand.hybrid.runtime.run_external", external)
    app.post("bot", {"project_id": project, "text": "Independent workers"})
    plan, = board(app, project)["plans"]
    response = approve(app, plan)
    try:
        all_active.wait(timeout=3)
        ids = response["plan"]["task_ids"]
        assert set(response["dispatch"]["started"]) == {ids["alpha"], ids["beta"]}
        assert ids["gamma"] not in app.active
    finally:
        release.set()
    assert len(board(app, project)["attempts"]) == 3
