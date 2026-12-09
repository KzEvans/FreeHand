"""Explicit task worktrees and private artifact receipts for the local workbench."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

_FULL_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def init_local_projects(store):
    with store._tx(True) as db:
        db.execute("CREATE TABLE IF NOT EXISTS hybrid_worktrees (task_id TEXT PRIMARY KEY REFERENCES tasks, "
                   "source TEXT NOT NULL, path TEXT NOT NULL, branch TEXT NOT NULL, base TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS hybrid_artifacts (id TEXT PRIMARY KEY, "
                   "task_id TEXT NOT NULL REFERENCES tasks, project_id TEXT NOT NULL REFERENCES projects, "
                   "scope TEXT NOT NULL, doc TEXT NOT NULL)")


def _git(root, *args, timeout=10):
    try:
        p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args], capture_output=True,
                           text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("Git could not confirm the task worktree; inspect it before retrying.") from None
    if p.returncode:
        raise ValueError("Git refused the worktree operation; check the local branch and path before retrying.")
    return p.stdout.strip()


def list_project_worktrees(store, project_id):
    with store._tx() as db:
        rows = db.execute("SELECT w.* FROM hybrid_worktrees w JOIN tasks t ON w.task_id=t.id "
                          "WHERE t.project_id=?", (project_id,)).fetchall()
        return {r["task_id"]: dict(r) for r in rows}


def worktree_receipt(store, task_id):
    with store._tx() as db:
        row = db.execute("SELECT * FROM hybrid_worktrees WHERE task_id=?", (task_id,)).fetchone()
        return dict(row) if row else None


def ensure_worktree(store, task_id, root, parent, base):
    if not isinstance(base, str) or not _FULL_COMMIT.fullmatch(base):
        raise ValueError("Pin the exact baseline commit before creating a worktree.")
    root = Path(root).resolve(strict=True)
    if Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("Select the root of the trusted Git repository.")
    if _git(root, "rev-parse", "--verify", base + "^{commit}") != base:
        raise ValueError("Baseline is not a commit in this repository.")
    tag = hashlib.sha256(task_id.encode()).hexdigest()[:20]
    parent = Path(parent)
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink():
        raise ValueError("The worktree parent must not be a symbolic link.")
    path, branch = parent.resolve() / tag, "hybrid/" + tag
    receipt = {"task_id": task_id, "source": str(root), "path": str(path), "branch": branch, "base": base}
    with store._tx(True) as db:
        task = store._one(db, "tasks", task_id)
        if task["status"] not in {"queued", "waiting_resource"}:
            raise ValueError("Create the worktree before launching the task.")
        known = db.execute("SELECT * FROM hybrid_worktrees WHERE task_id=?", (task_id,)).fetchone()
        if known and dict(known) != receipt:
            raise ValueError("This task is already pinned to a different worktree.")
        if not known:
            db.execute("INSERT INTO hybrid_worktrees VALUES(?,?,?,?,?)", tuple(receipt.values()))
    if path.is_symlink():
        raise ValueError("The worktree path must not be a symbolic link.")
    if not path.exists():
        _git(root, "worktree", "add", "-b", branch, str(path), base, timeout=120)
    validate_worktree(receipt)
    return receipt


def validate_worktree(receipt):
    path = Path(receipt["path"])
    if path.is_symlink() or not path.is_dir() or Path(_git(path, "rev-parse", "--show-toplevel")).resolve() != path:
        raise ValueError("The pinned worktree is missing or was replaced.")
    if _git(path, "branch", "--show-current") != receipt["branch"]:
        raise ValueError("The pinned worktree branch changed.")
    if _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir") != _git(
            receipt["source"], "rev-parse", "--path-format=absolute", "--git-common-dir"):
        raise ValueError("The worktree no longer belongs to the original repository.")
    _git(path, "merge-base", "--is-ancestor", receipt["base"], "HEAD")
    return path


def save_artifact(store, task, scope, metadata):
    packed = json.dumps(metadata, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(json.dumps([task["id"], scope, packed]).encode()).hexdigest()
    with store._tx(True) as db:
        db.execute("INSERT OR IGNORE INTO hybrid_artifacts VALUES(?,?,?,?,?)",
                   (digest, task["id"], task["project_id"], scope, packed))
    return {"id": digest, "task_id": task["id"], **metadata}


def artifact_receipt(store, project, artifact_id=None):
    store.get_project(project)
    with store._tx() as db:
        rows = db.execute(
            "SELECT * FROM hybrid_artifacts WHERE project_id=? AND (? IS NULL OR id=?) ORDER BY rowid DESC LIMIT 100",
            (project, artifact_id, artifact_id)).fetchall()
        return [{"id": r["id"], "task_id": r["task_id"], "scope": r["scope"], **json.loads(r["doc"])} for r in rows]
