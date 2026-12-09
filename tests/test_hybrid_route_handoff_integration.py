import json
import time

import pytest

from freehand.hybrid.service import Service
from freehand.hybrid.state import Store
from test_hybrid_orchestration import board, node


def test_approved_text_worker_uses_qualified_native_when_claude_quota_is_empty(tmp_path, monkeypatch):
    config = tmp_path / "settings.json"
    now = time.time()
    identity = "siwc:" + "a" * 64

    def profile(account, model, remaining):
        return {
            "verified_subscription": True, "verified_no_overage": True, "verified_text_only": True,
            "account": account, "quota_pool": "fixture", "quota_unit": "requests", "model": model,
            "models": [model], "efforts": ["high"], "quality_by_task": {"text": 2},
            "observations": [{"window": "default", "remaining": remaining, "observed_at": now - 1,
                              "valid_until": now + 60, "source": "synthetic"}],
        }

    config.write_text(json.dumps({"text_dispatch": {"runtimes": ["claude", "native"], "effort": "high"},
                                  "runtimes": {"claude": profile("claude-account", "claude-opus-5-5", 0),
                                               "native": profile(identity, "gpt-6.2-sol", 3)}}))
    app = Service(tmp_path, tmp_path / "state" / "db.sqlite", config)
    project = app.post("projects", {"name": "Fixture"})["project"]["id"]
    calls = []

    def run(prompt, **kwargs):
        assert kwargs["account_ref"] == identity and kwargs["effort"] == "high"
        assert kwargs["overages_disabled"] is True
        calls.append(prompt)
        yield {"kind": "started"}
        yield {"kind": "completed", "text": "Tool-free fixture."}

    monkeypatch.setattr("freehand.hybrid.native.run_text_only", run)
    monkeypatch.setattr("freehand.hybrid.runtime.run_external", lambda *_a, **_k: pytest.fail("No fallback"))
    with Store(app.database) as store:
        plan = store.create_plan(project, "Plan", [node("next")])
    p = app.post("plan-review", {"project_id": project, "plan_id": plan["id"], "revision": plan["revision"],
                                 "digest": plan["digest"], "decision": "approved"})["plan"]
    snapshot = board(app, project)
    assert len(calls) == 1
    assert snapshot["attempts"][0]["runtime"] == "native"
    assert next(t for t in snapshot["tasks"] if t["id"] == p["task_ids"]["next"])["status"] == "partial"


def test_explicit_plan_material_is_rechecked_before_a_later_runtime_can_use_it(tmp_path):
    app = Service(tmp_path, tmp_path / "state" / "db.sqlite")
    project = app.post("projects", {"name": "Source scope"})["project"]["id"]
    task = app.post("tasks", {"project_id": project, "title": "Receipt"})["task"]["id"]
    path = tmp_path / "notes.md"
    path.write_text("pinned fixture")
    artifact = app.post("register-artifact", {"task_id": task, "path": "notes.md"})["artifact"]
    with Store(app.database) as store:
        first = app._sources(store, project, [artifact["id"]])
        second = app._sources(store, project, [artifact["id"]])
        assert first["entries"][0]["text"] == second["entries"][0]["text"]
        assert second["entries"][0]["cache_hit"] is True
        path.write_text("changed fixture")
        with pytest.raises(ValueError, match="new version"):
            app._sources(store, project, [artifact["id"]])
        with pytest.raises(ValueError, match="not selected"):
            app._bind_plan(store, project, [dict(node("next"), artifact_ids=[artifact["id"]])], [])


def test_native_resume_requires_rechecked_artifacts_explicitly(tmp_path, monkeypatch):
    now = time.time()
    options = tmp_path / "native.json"
    options.write_text(json.dumps({"runtimes": {"native": {
        "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
        "quota_pool": "default", "quota_unit": "requests", "model": "fixture-native", "models": ["fixture-native"],
        "observations": [{"window": "default", "remaining": 9, "observed_at": now - 1, "valid_until": now + 90,
                          "source": "fixture"}],
    }}}))
    app = Service(tmp_path, tmp_path / "db" / "state.sqlite", options)
    project = app.post("projects", {"name": "Resume scope"})["project"]["id"]
    task = app.post("tasks", {"project_id": project, "title": "Read selected evidence"})["task"]["id"]
    path = tmp_path / "evidence.md"
    path.write_text("Previously selected")
    ref = app.post("register-artifact", {"task_id": task, "path": "evidence.md"})["artifact"]["id"]
    calls = []

    def native(prompt, **opts):
        calls.append(opts.get("resume_id"))
        yield {"kind": "started"}
        yield {"kind": "session", "session_id": "mock-native"}
        yield {"kind": "completed", "text": "Answer grounded in the selected file."}

    monkeypatch.setattr("freehand.hybrid.service._native_stream", native)
    app.post("run", {"task_id": task, "runtime": "native", "artifact_ids": [ref]})
    board(app, project)
    with pytest.raises(ValueError, match="explicitly inherit"):
        app.post("run", {"task_id": task, "runtime": "native", "resume": True})
    app.post("run", {"task_id": task, "runtime": "native", "resume": True, "inherit_sources": True})
    board(app, project)
    assert calls == [None, "mock-native"]
    path.write_text("New contents with no approval.")
    with pytest.raises(ValueError, match="new version"):
        app.post("run", {"task_id": task, "runtime": "native", "resume": True, "inherit_sources": True})
    assert calls == [None, "mock-native"]
