import subprocess
from pathlib import Path

import pytest

from freehand.hybrid.service import Service


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True, stderr=subprocess.DEVNULL).strip()


def test_task_worktree_keeps_work_out_of_original_checkout(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "worktree-test@example.invalid")
    git(repo, "config", "user.name", "Temporary Worktree Test")
    (repo / "evidence.md").write_text("base version")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "fixture")
    base = git(repo, "rev-parse", "HEAD")
    app = Service(repo, tmp_path / "data" / "state.sqlite")
    project = app.post("projects", {"name": "Fixture"})["project"]["id"]
    task = app.post("tasks", {"project_id": project, "title": "Research code change"})["task"]["id"]
    with pytest.raises(ValueError, match="exact baseline"):
        app.post("task-worktree", {"task_id": task, "base": "HEAD"})
    run = {"task_id": task, "base": base}
    receipt = app.post("task-worktree", run)["worktree"]
    assert app.post("task-worktree", run)["worktree"] == receipt
    work = Path(receipt["path"])
    assert work != repo and git(work, "branch", "--show-current") == receipt["branch"]
    (work / "evidence.md").write_text("worker version")
    assert git(repo, "status", "--short") == ""
    artifact = app.post("register-artifact", {"task_id": task, "path": "evidence.md"})["artifact"]
    query = {"project_id": project, "artifact_id": artifact["id"], "excerpt": "1"}
    assert app.get("artifacts", query)["page"]["text"] == "worker version"
    (work / "evidence.md").write_text("changed evidence")
    with pytest.raises(ValueError):
        app.get("artifacts", query)
    other = app.post("projects", {"name": "Other"})["project"]["id"]
    with pytest.raises(KeyError):
        app.get("artifacts", {**query, "project_id": other})
    assert app.get("artifacts", {"project_id": other})["artifacts"] == []
