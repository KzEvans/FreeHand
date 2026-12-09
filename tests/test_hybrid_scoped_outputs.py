import json
import subprocess
from pathlib import Path

import pytest

from freehand.hybrid.owned_outputs import write_new
from freehand.hybrid.service import Service
from freehand.hybrid.state import Store
from test_hybrid_workflows import approve, wait_idle


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, stderr=subprocess.DEVNULL).strip()


def test_scoped_output_requires_explicit_plan_review_and_preserves_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init")
    git(root, "config", "user.name", "FreeHand fixture")
    git(root, "config", "user.email", "fixture@example.invalid")
    (root / "baseline.md").write_text("Original evidence.")
    git(root, "add", "baseline.md")
    git(root, "commit", "-m", "Fixture")
    cfg = tmp_path / "local.json"
    cfg.write_text("{}")
    app = Service(root, tmp_path / "data" / "workbench.sqlite3", cfg)
    project = app.post("projects", {"name": "Example"})["project"]["id"]
    target = app.post("tasks", {"project_id": project, "title": "Isolated output"})["task"]["id"]
    tree = app.post("task-worktree", {"task_id": target, "base": git(root, "rev-parse", "HEAD")})["worktree"]
    cfg.write_text(json.dumps({"workflows": {"report": {
        "project_id": project, "title": "Create local fixture report", "steps": [
            {"tool": "output.write_text", "worktree_task_id": target, "name": "report.md", "text": "# Approved"},
        ],
    }}}))
    plan = app.post("plan-workflow", {"project_id": project, "workflow": "report"})["plan"]
    assert plan["nodes"][0]["workflow"]["mutating"] is True
    outcome = Path(tree["path"]) / "hybrid-output" / "report.md"
    assert not outcome.exists()
    # Forging the display receipt never authorizes a write even on a plan marked direct.
    with Store(app.database) as store:
        direct = store.create_plan(project, plan["title"], plan["nodes"], dispatch_options={"direct": True})
    with pytest.raises(ValueError, match="explicitly"):
        app.post("plan-presented", {"project_id": project, "plan_id": direct["id"], "revision": direct["revision"],
                                   "digest": direct["digest"]})
    assert not outcome.exists()
    result = approve(app, plan)
    wait_idle(app)
    assert outcome.read_text() == "# Approved"
    assert (root / "baseline.md").read_text() == "Original evidence."
    assert not (root / "hybrid-output").exists()
    task_id = result["plan"]["task_ids"]["recipe"]
    assert len(app.get("artifacts", {"project_id": project})["artifacts"]) == 1
    approve(app, plan)
    with Store(app.database) as store:
        assert store.get_task(task_id)["status"] == "verified"
        assert len(store.attempts(task_id)) == 1


def test_output_no_replace_and_no_symlink_escape(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    assert write_new(root, "report.md", "One")["size"] == 3
    with pytest.raises(ValueError, match="already exists"):
        write_new(root, "report.md", "Two")
    assert (root / "hybrid-output" / "report.md").read_text() == "One"
    with pytest.raises(ValueError):
        write_new(root, "../outside.md", "No.")
    other = tmp_path / "other"
    other.mkdir()
    (other / "hybrid-output").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        write_new(other, "escaped.md", "No.")
    assert not (tmp_path / "escaped.md").exists()
