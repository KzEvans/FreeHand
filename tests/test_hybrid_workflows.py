"""Offline operator acceptance: no model, website, screen or real driver is used by these cases."""
import json
import time

import pytest

from freehand.hybrid.service import Service
from freehand.hybrid.state import Store
from freehand.hybrid.workflows import bind_nodes, workflows


def fixture(tmp_path, monkeypatch):
    config = tmp_path / "options.json"
    config.write_text("{}")
    app = Service(tmp_path, tmp_path / "state" / "db.sqlite", config)
    project = app.post("projects", {"name": "Fixture"})["project"]["id"]
    other = app.post("projects", {"name": "Other"})["project"]["id"]
    source = app.post("tasks", {"project_id": project, "title": "Registered source"})["task"]["id"]
    (tmp_path / "evidence.md").write_text("No real project data.")
    artifact = app.post("register-artifact", {"task_id": source, "path": "evidence.md"})["artifact"]
    driver = tmp_path / "fixture-driver"
    driver.write_text("Never executed: driver calls are mocked.")
    driver.chmod(0o700)
    settings = {"workflow_drivers": {"cua": str(driver)}, "workflows": {
        "version": {"project_id": project, "title": "Version evidence",
                    "steps": [{"tool": "artifact.recheck", "artifact_id": artifact["id"]}]},
        "screen": {"project_id": project, "title": "Check observer",
                   "steps": [{"tool": "cua.status", "scope": {"display": "fixture"}}]},
    }}
    config.write_text(json.dumps(settings))
    events = []

    def observe(database, attempt, index, step):
        events.append(step["tool"])
        return {"tool": step["tool"], "observation": "mock-observation"}

    monkeypatch.setattr("freehand.hybrid.service.perform_bridge", observe)
    return app, project, other, settings, events


def wait_idle(app):
    expires = time.monotonic() + 5
    while app.busy() and time.monotonic() < expires:
        time.sleep(.01)
    assert not app.busy()


def approve(app, plan):
    return app.post("plan-review", {
        "project_id": plan["project_id"], "plan_id": plan["id"], "decision": "approved",
        "revision": plan["revision"], "digest": plan["digest"],
    })


def test_approved_recipes_complete_and_unlock_dependencies_without_a_model(tmp_path, monkeypatch):
    app, project, other, settings, events = fixture(tmp_path, monkeypatch)
    monkeypatch.setattr("freehand.hybrid.runtime.run_external", lambda *_a, **_k: pytest.fail("Unexpected model call"))
    assert app.get("workflows", {"project_id": other}) == {"workflows": []}
    specs = workflows(settings, project)
    with Store(app.database) as store:
        plan = store.create_plan(project, "Chain", bind_nodes([
            {"id": "inspect", "title": "Inspect", "mode": "workflow", "workflow": "screen",
             "depends_on": ["verify"]},
            {"id": "verify", "title": "Verify", "mode": "workflow", "workflow": "version"},
        ], specs))
    assert not events and not app.busy()
    result = approve(app, plan)
    wait_idle(app)
    assert events == ["cua.status"]
    with Store(app.database) as store:
        ids = result["plan"]["task_ids"]
        for task_id in ids.values():
            assert store.get_task(task_id)["status"] == "verified"
            assert len(store.attempts(task_id)) == 1
            assert not store.unresolved_actions(task_id)
    approve(app, plan)
    assert events == ["cua.status"]


def test_revision_and_driver_change_block_a_previously_shown_recipe(tmp_path, monkeypatch):
    app, project, other, settings, events = fixture(tmp_path, monkeypatch)
    plan = app.post("plan-workflow", {"project_id": project, "workflow": "screen"})["plan"]
    with pytest.raises(ValueError):
        app.post("plan-workflow", {"project_id": other, "workflow": "screen"})
    # A recipe change is not granted by the previously displayed approval.
    settings["workflows"]["screen"]["steps"][0]["scope"]["display"] = "different"
    app.config_path.write_text(json.dumps(settings))
    response = approve(app, plan)
    assert response["dispatch"]["started"] == []
    assert "changed" in response["dispatch"]["held"][0]["reason"]
    assert not events


def test_wrong_artifact_stops_dependents_and_does_not_mark_semantic_success(tmp_path, monkeypatch):
    app, project, _, settings, events = fixture(tmp_path, monkeypatch)
    with Store(app.database) as store:
        plan = store.create_plan(project, "Chain", bind_nodes([
            {"id": "verify", "title": "Verified source", "mode": "workflow", "workflow": "version"},
            {"id": "then", "title": "Next action", "mode": "workflow", "workflow": "screen",
             "depends_on": ["verify"]},
        ], workflows(settings, project)))
    (tmp_path / "evidence.md").write_text("Unreviewed replacement.")
    approved = approve(app, plan)["plan"]
    wait_idle(app)
    with Store(app.database) as store:
        assert store.get_task(approved["task_ids"]["verify"])["status"] == "waiting_resource"
        assert store.get_task(approved["task_ids"]["then"])["status"] == "queued"
    assert not events


def test_recipe_cannot_enable_mutation_or_expand_a_model_supplied_scope(tmp_path, monkeypatch):
    _, project, _, settings, _ = fixture(tmp_path, monkeypatch)
    safe = workflows(settings, project)
    with pytest.raises(ValueError):
        bind_nodes([{"id": "bad", "mode": "workflow", "workflow": {"tool": "cua.click"}}], safe)
    settings["workflows"]["screen"]["steps"][0]["tool"] = "cua.click"
    with pytest.raises(ValueError, match="read-only"):
        workflows(settings, project)
