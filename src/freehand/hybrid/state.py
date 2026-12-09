"""Durable state for the opt-in Hybrid control plane. Never launches a model or executes an event."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PurePosixPath


class StateError(ValueError):
    """Invalid state transition, stale write, or invalid input."""


STATUSES = frozenset(("queued", "running", "waiting_user", "waiting_resource", "quota_limited", "paused",
                      "cancel_requested", "cancelled", "failed", "partial", "verified"))
WAIT = frozenset(("waiting_user", "waiting_resource", "quota_limited"))
STOP = frozenset(("paused", "cancelled", "failed", "partial", "verified"))
# A runtime's success signal is not proof of the user's acceptance criteria.
IMPORTANT = frozenset(("artifact", "finished", "error", "cancelled", "blocked", "decision", "action_unknown",
                       "action_result", "validation", "instruction", "user", "assistant", "status", "verified",
                       "checkpoint"))
EVENTS = IMPORTANT | {"started", "progress", "output", "tool", "usage", "session", "diagnostic"}
RESERVED = frozenset(("instruction", "status", "verified", "checkpoint"))
PLAN_LIMIT = 32
PLAN_SIZE = 128 * 1024
PLAN_STATUSES = ("pending", "approved", "rejected")
_NODE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects, parent_id TEXT REFERENCES tasks,
    title TEXT NOT NULL, role TEXT, status TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1, priority INTEGER NOT NULL DEFAULT 0, instruction TEXT NOT NULL DEFAULT '',
    active_attempt TEXT, created TEXT NOT NULL, updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_by_project ON tasks(project_id);
CREATE TABLE IF NOT EXISTS roles (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects, task_id TEXT REFERENCES tasks,
    kind TEXT NOT NULL, name TEXT NOT NULL, description TEXT NOT NULL, preferred_runtime TEXT, preferred_model TEXT,
    quality TEXT NOT NULL, memory_ref TEXT, version INTEGER NOT NULL, archived INTEGER NOT NULL, created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS role_by_project ON roles(project_id);
CREATE TABLE IF NOT EXISTS role_bindings (
    task_id TEXT PRIMARY KEY REFERENCES tasks, role_id TEXT NOT NULL REFERENCES roles
);
CREATE TABLE IF NOT EXISTS attempt_roles (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts, role_id TEXT NOT NULL REFERENCES roles,
    role_version INTEGER NOT NULL, snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deps (task_id TEXT NOT NULL REFERENCES tasks, depends_on TEXT NOT NULL REFERENCES tasks,
                                PRIMARY KEY(task_id,depends_on));
CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks, revision INTEGER NOT NULL, runtime TEXT NOT NULL,
    model TEXT, account TEXT, session_id TEXT, phase TEXT NOT NULL, status TEXT NOT NULL,
    last_seq INTEGER NOT NULL DEFAULT -1, epoch INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attempts_by_task ON attempts(task_id);
CREATE TABLE IF NOT EXISTS session_owners (
    runtime TEXT NOT NULL, account TEXT NOT NULL, session_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks,
    phase TEXT NOT NULL, model TEXT NOT NULL, PRIMARY KEY(runtime,account,session_id)
);
CREATE TABLE IF NOT EXISTS events (
    cursor INTEGER PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects, task_id TEXT REFERENCES tasks,
    attempt_id TEXT REFERENCES attempts, event_id TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
    seq INTEGER, applied INTEGER NOT NULL, important INTEGER NOT NULL, created TEXT NOT NULL,
    UNIQUE(attempt_id,event_id)
);
CREATE INDEX IF NOT EXISTS events_by_project ON events(project_id,cursor);
CREATE INDEX IF NOT EXISTS events_by_task ON events(task_id,cursor);
CREATE TABLE IF NOT EXISTS checkpoints (
    id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts, task_id TEXT NOT NULL REFERENCES tasks,
    revision INTEGER NOT NULL, epoch INTEGER NOT NULL, cursor INTEGER NOT NULL, state TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS checkpoint_for_task ON checkpoints(task_id);
CREATE TABLE IF NOT EXISTS injections (attempt_id TEXT NOT NULL REFERENCES attempts, epoch INTEGER NOT NULL,
                                       cursor INTEGER NOT NULL, PRIMARY KEY(attempt_id,epoch));
CREATE TABLE IF NOT EXISTS reads (
    attempt_id TEXT NOT NULL REFERENCES attempts, epoch INTEGER NOT NULL, source TEXT NOT NULL, version TEXT NOT NULL,
    fragment TEXT NOT NULL, scope TEXT NOT NULL, retention TEXT NOT NULL,
    PRIMARY KEY(attempt_id,epoch,source,version,fragment,scope)
);
CREATE TABLE IF NOT EXISTS actions (
    task_id TEXT NOT NULL REFERENCES tasks, action_id TEXT NOT NULL, attempt_id TEXT NOT NULL REFERENCES attempts,
    description TEXT NOT NULL, state TEXT NOT NULL, evidence TEXT NOT NULL, updated TEXT NOT NULL,
    PRIMARY KEY(task_id,action_id)
);
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects, origin_task_id TEXT REFERENCES tasks,
    workspace TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
    revision INTEGER NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL, review_note TEXT, reviewed TEXT,
    direct INTEGER NOT NULL CHECK(direct IN (0,1))
);
CREATE INDEX IF NOT EXISTS plans_by_project ON plans(project_id,created);
CREATE TABLE IF NOT EXISTS plan_revisions (
    plan_id TEXT NOT NULL REFERENCES plans, revision INTEGER NOT NULL, digest TEXT NOT NULL, body TEXT NOT NULL,
    created TEXT NOT NULL, PRIMARY KEY(plan_id,revision)
);
CREATE TABLE IF NOT EXISTS plan_tasks (
    plan_id TEXT NOT NULL, revision INTEGER NOT NULL, node_id TEXT NOT NULL,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks,
    PRIMARY KEY(plan_id,node_id), FOREIGN KEY(plan_id,revision) REFERENCES plan_revisions(plan_id,revision)
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _text(value, label, limit=16384):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise StateError(f"Invalid {label}")
    return value


def _key(value, label="id"):
    return _text(value, label, 512)


def _uid(value=None):
    return uuid.uuid4().hex if value is None else _key(value)


def _int(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2 ** 63:
        raise StateError(f"Invalid {label}")
    return value


def _pack(obj):
    if not isinstance(obj, dict):
        raise StateError("Expected a JSON object")
    try:
        data = json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise StateError("Invalid JSON object") from exc
    if len(data.encode()) > 1_048_576:
        raise StateError("Event too large: save a bounded excerpt and an artifact reference")
    return data


def _rows(rows):
    return [dict(row) for row in rows]


def _decode(row, field="payload"):
    data = dict(row)
    data[field] = json.loads(data[field])
    return data


def _node_id(value):
    if not isinstance(value, str) or not _NODE_ID.fullmatch(value):
        raise StateError("Invalid plan node ID")
    return value


def _workspace(value):
    # Path resolution remains the launcher's job; approval covers the specified relative path only.
    _text(value, "plan workspace", 1024)
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or str(path) != value or "\\" in value:
        raise StateError("Plan workspace must be a normalized relative path")
    return value


def _ordered_nodes(graph, label):
    try:
        return tuple(TopologicalSorter(graph).static_order())
    except CycleError:
        raise StateError(f"Cyclic plan {label}") from None


def _plan_nodes(nodes):
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= PLAN_LIMIT:
        raise StateError(f"A plan must have 1–{PLAN_LIMIT} nodes")
    allowed = {"id", "title", "instruction", "role_id", "priority", "parent_id", "depends_on", "mode", "workflow", "artifact_ids"}
    normalized = {}
    for raw in nodes:
        if not isinstance(raw, dict) or not raw.keys() <= allowed:
            raise StateError("A plan node contains an unknown field")
        key = _node_id(raw.get("id"))
        if key in normalized:
            raise StateError("Duplicate plan node ID")
        title = _text(raw.get("title"), "plan node title", 500)
        instruction = raw.get("instruction", "")
        if instruction != "":
            _text(instruction, "plan node instruction", 8000)
        role = raw.get("role_id")
        if role is not None:
            _key(role, "plan node role")
        priority = _int(raw.get("priority", 0), "plan node priority")
        if priority > 1000:
            raise StateError("Plan node priority must be between 0 and 1000")
        parent = raw.get("parent_id")
        if parent is not None:
            _node_id(parent)
        deps = raw.get("depends_on", [])
        if not isinstance(deps, list) or len(deps) > PLAN_LIMIT:
            raise StateError("Invalid plan dependencies")
        deps = sorted(_node_id(d) for d in deps)
        if len(set(deps)) != len(deps):
            raise StateError("Duplicate plan dependency")
        mode = raw.get("mode", "text")
        if mode not in ("text", "manual", "workflow"):
            raise StateError("Plan node mode must be text, manual or workflow")
        normalized[key] = dict(id=key, title=title, instruction=instruction, role_id=role, priority=priority,
                               parent_id=parent, depends_on=deps, mode=mode)
        seal = raw.get("workflow")
        if mode == "workflow":
            if not isinstance(seal, dict) or set(seal) - {"mutating"} != {"id", "title", "digest", "steps"}:
                raise StateError("Workflow must be bound to a reviewed local recipe")
            if "mutating" in seal and seal["mutating"] is not True:
                raise StateError("Workflow must be bound to a reviewed local recipe")
            digest, steps = seal["digest"], seal["steps"]
            if (not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
                    or not isinstance(steps, list) or not 1 <= len(steps) <= 8):
                raise StateError("Invalid workflow binding")
            normalized[key]["workflow"] = {
                "id": _text(seal["id"], "workflow id", 40), "title": _text(seal["title"], "workflow title", 120),
                "digest": digest, "steps": [_text(step, "workflow step", 600) for step in steps],
            }
            if seal.get("mutating") is True:
                normalized[key]["workflow"]["mutating"] = True
        elif "workflow" in raw:
            raise StateError("A workflow binding requires a workflow node")
        if "artifact_ids" in raw:
            ids = raw["artifact_ids"]
            if (mode != "text" or not isinstance(ids, list) or len(ids) > 4
                    or any(not isinstance(aid, str) or len(aid) != 64
                           or any(c not in "0123456789abcdef" for c in aid) for aid in ids)
                    or len(ids) != len(set(ids))):
                raise StateError("Invalid explicit text-worker artifact references.")
            normalized[key]["artifact_ids"] = ids
    hierarchy = {}
    dependencies = {}
    for key, node in normalized.items():
        parent = node["parent_id"]
        deps = node["depends_on"]
        if parent is not None and parent not in normalized or any(d not in normalized for d in deps):
            raise StateError("Plan edge references an unknown node")
        hierarchy[key] = () if parent is None else (parent,)
        dependencies[key] = deps
    # Containment does not create an execution dependency, and the two graphs need separate cycle checks.
    _ordered_nodes(hierarchy, "hierarchy")
    _ordered_nodes(dependencies, "dependencies")
    return list(normalized.values())


class Store:
    """One connection per process or share an instance across threads. Writes are short serialized transactions."""

    def __init__(self, path):
        if str(path) != ":memory:":
            file = Path(path).expanduser()
            file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(file, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.close(fd)
            path = str(file)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, isolation_level=None, timeout=10, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self):
        with self._lock:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    @contextmanager
    def _tx(self, write=False):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    @staticmethod
    def _one(db, table, id_):
        row = db.execute("SELECT * FROM " + table + " WHERE id=?", (_key(id_),)).fetchone()
        if row is None:
            raise KeyError(f"Unknown {table}: {id_}")
        return dict(row)

    @staticmethod
    def _log(db, project, task, run, event_id, kind, payload, *, seq=None, applied=True, important=None):
        important = kind in IMPORTANT and applied if important is None else important
        return db.execute(
            "INSERT INTO events(project_id,task_id,attempt_id,event_id,kind,payload,seq,applied,important,created) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (project, task, run, event_id, kind, _pack(payload), seq, int(applied), int(important), _now())
        ).lastrowid

    @staticmethod
    def _update_task(db, task_id, status):
        db.execute("UPDATE tasks SET status=?,version=version+1,updated=? WHERE id=?", (status, _now(), task_id))
        if status in {"verified", "cancelled"}:
            db.execute("UPDATE roles SET archived=1,version=version+1 WHERE task_id=? AND kind='temporary' "
                       "AND archived=0", (task_id,))

    def create_project(self, name, *, project_id=None):
        name = _text(name, "project name", 500)
        pid = _uid(project_id)
        with self._tx(True) as db:
            db.execute("INSERT OR IGNORE INTO projects VALUES(?,?,?)", (pid, name, _now()))
            row = self._one(db, "projects", pid)
            if row["name"] != name:
                raise StateError("Project ID already assigned")
            return row

    def get_project(self, project_id):
        with self._tx() as db:
            return self._one(db, "projects", project_id)

    def list_projects(self):
        with self._tx() as db:
            return _rows(db.execute("SELECT * FROM projects ORDER BY created,id"))

    def create_task(self, project_id, title, *, parent_id=None, role=None, task_id=None, priority=0):
        title = _text(title, "task title", 8192)
        tid, priority = _uid(task_id), _int(priority, "priority")
        if role is not None:
            _text(role, "role", 512)
        with self._tx(True) as db:
            self._one(db, "projects", project_id)
            if parent_id is not None and self._one(db, "tasks", parent_id)["project_id"] != project_id:
                raise StateError("Parent task belongs to another project")
            old = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            if old:
                identity = (old["project_id"], old["parent_id"], old["title"], old["role"])
                if identity != (project_id, parent_id, title, role):
                    raise StateError("Task ID already assigned")
                return dict(old)
            now = _now()
            db.execute("INSERT INTO tasks(id,project_id,parent_id,title,role,status,priority,created,updated) "
                       "VALUES(?,?,?,?,?,'queued',?,?,?)",
                       (tid, project_id, parent_id, title, role, priority, now, now))
            self._log(db, project_id, tid, None, _uid(), "status", {"status": "queued"})
            return self._one(db, "tasks", tid)

    def get_task(self, task_id):
        with self._tx() as db:
            task = self._one(db, "tasks", task_id)
            row = db.execute("SELECT role_id FROM role_bindings WHERE task_id=?", (task_id,)).fetchone()
            link = db.execute("SELECT plan_id,node_id FROM plan_tasks WHERE task_id=?", (task_id,)).fetchone()
            return {**task, "role_id": row["role_id"] if row else None, "plan_id": link["plan_id"] if link else None,
                    "plan_node_id": link["node_id"] if link else None}

    def add_dependency(self, task_id, depends_on):
        with self._tx(True) as db:
            task = self._one(db, "tasks", task_id)
            other = self._one(db, "tasks", depends_on)
            if task["project_id"] != other["project_id"]:
                raise StateError("Dependencies cannot cross projects")
            cycle = db.execute("WITH RECURSIVE chain(id) AS (VALUES (?) UNION SELECT d.depends_on FROM deps d "
                               "JOIN chain c ON d.task_id=c.id) SELECT 1 FROM chain WHERE id=?",
                               (depends_on, task_id)).fetchone()
            if cycle:
                raise StateError("Cyclic dependency")
            if task["status"] != "queued":
                raise StateError("Can change dependencies only before dispatch")
            db.execute("INSERT OR IGNORE INTO deps VALUES(?,?)", (task_id, depends_on))

    def board(self, project_id):
        with self._tx() as db:
            project = self._one(db, "projects", project_id)
            tasks = _rows(db.execute("SELECT t.*,b.role_id,p.plan_id,p.node_id AS plan_node_id FROM tasks t "
                                     "LEFT JOIN role_bindings b ON b.task_id=t.id "
                                     "LEFT JOIN plan_tasks p ON p.task_id=t.id "
                                     "WHERE t.project_id=? ORDER BY t.created,t.id", (project_id,)))
            dependencies = _rows(db.execute("SELECT d.* FROM deps d JOIN tasks t ON t.id=d.task_id "
                                           "WHERE t.project_id=? ORDER BY d.task_id,d.depends_on", (project_id,)))
            runs = _rows(db.execute("SELECT a.*,r.role_id,r.role_version FROM attempts a JOIN tasks t "
                                    "ON t.id=a.task_id LEFT JOIN attempt_roles r ON r.attempt_id=a.id "
                                    "WHERE t.project_id=? "
                                    "ORDER BY a.created,a.id", (project_id,)))
            roles = _rows(db.execute("SELECT * FROM roles WHERE project_id=? ORDER BY created,id", (project_id,)))
            return {"project": project, "tasks": tasks, "dependencies": dependencies, "attempts": runs, "roles": roles}

    def attempts(self, task_id):
        with self._tx() as db:
            self._one(db, "tasks", task_id)
            return _rows(db.execute("SELECT * FROM attempts WHERE task_id=? ORDER BY rowid", (task_id,)))

    def get_attempt(self, attempt_id):
        with self._tx() as db:
            return self._one(db, "attempts", attempt_id)

    def revise(self, task_id, instruction, *, expected_revision=None):
        instruction = _text(instruction, "instruction")
        with self._tx(True) as db:
            task = self._one(db, "tasks", task_id)
            if expected_revision is not None and expected_revision != task["revision"]:
                raise StateError("Instruction revision changed")
            # Do not start a second worker while the old one may still be executing.
            status = "cancel_requested" if task["status"] in {"running", "cancel_requested"} else "queued"
            db.execute("UPDATE tasks SET instruction=?,revision=revision+1,version=version+1,status=?,updated=? "
                       "WHERE id=?", (instruction, status, _now(), task_id))
            self._log(db, task["project_id"], task_id, None, _uid(), "instruction",
                      {"instruction": instruction, "revision": task["revision"]+1, "supersedes": task["revision"]})
            return self._one(db, "tasks", task_id)

    def post_message(self, project_id, role, text, *, task_id=None):
        if role not in {"user", "assistant"}:
            raise StateError("Unknown message role")
        message = _text(text, "message", 200000)
        with self._tx(True) as db:
            self._one(db, "projects", project_id)
            if task_id is not None and self._one(db, "tasks", task_id)["project_id"] != project_id:
                raise StateError("Task not in project")
            return self._log(db, project_id, task_id, None, _uid(), role, {"text": message})

    def timeline(self, project_id, *, after=0, limit=100, task_id=None, important_only=False):
        _int(after, "cursor")
        if not 1 <= _int(limit, "limit") <= 500:
            raise StateError("Limit must be between 1 and 500")
        with self._tx() as db:
            self._one(db, "projects", project_id)
            sql, args = "SELECT * FROM events WHERE project_id=? AND cursor>?", [project_id, after]
            if task_id is not None:
                sql += " AND task_id=?"
                args.append(_key(task_id))
            if important_only:
                sql += " AND important=1"
            return [_decode(r) for r in db.execute(sql + " ORDER BY cursor LIMIT ?", (*args, limit))]

    def timeline_tail(self, project_id, *, limit=100, task_id=None, important_only=False):
        """Return the most recent bounded page in ascending order without scanning older history."""
        if not 1 <= _int(limit, "limit") <= 500:
            raise StateError("Limit must be between 1 and 500")
        with self._tx() as db:
            self._one(db, "projects", project_id)
            sql, args = "SELECT * FROM events WHERE project_id=?", [project_id]
            if task_id is not None:
                sql += " AND task_id=?"
                args.append(_key(task_id))
            if important_only:
                sql += " AND important=1"
            records = db.execute(sql + " ORDER BY cursor DESC LIMIT ?", (*args, limit)).fetchall()
            return [_decode(r) for r in reversed(records)]

    @staticmethod
    def _bind(db, attempt, session_id):
        sid = _key(session_id, "session")
        if attempt["session_id"] not in (None, sid):
            raise StateError("Attempt already bound to another session")
        key = (attempt["runtime"], attempt["account"] or "", sid)
        owner = (attempt["task_id"], attempt["phase"], attempt["model"] or "")
        row = db.execute("SELECT task_id,phase,model FROM session_owners WHERE runtime=? "
                         "AND account=? AND session_id=?", key).fetchone()
        if row is not None and tuple(row) != owner:
            raise StateError("Session belongs to another task, phase, or model")
        db.execute("INSERT OR IGNORE INTO session_owners VALUES(?,?,?,?,?,?)", (*key, *owner))
        db.execute("UPDATE attempts SET session_id=? WHERE id=?", (sid, attempt["id"]))

    def start_attempt(self, task_id, runtime, *, model=None, account=None, session_id=None, phase="work",
                      attempt_id=None, expected_plan=None):
        rid = _uid(attempt_id)
        _key(runtime, "runtime")
        _key(phase, "phase")
        for val, label in ((model, "model"), (account, "account")):
            if val is not None:
                _key(val, label)
        with self._tx(True) as db:
            task = self._one(db, "tasks", task_id)
            required_mode = {"plan-worker": "text", "plan-workflow": "workflow"}.get(phase)
            if required_mode or expected_plan is not None:
                self._expect_task_plan(db, task, expected_plan, required_mode=required_mode)
            old = db.execute("SELECT * FROM attempts WHERE id=?", (rid,)).fetchone()
            if old:
                if any(old[key] != value for key, value in (("task_id", task_id), ("runtime", runtime),
                       ("model", model), ("account", account), ("phase", phase), ("revision", task["revision"]))):
                    raise StateError("Attempt ID already assigned")
                return dict(old)
            if task["status"] in {"running", "cancel_requested", "cancelled", "verified"}:
                raise StateError("Task cannot start from current status")
            live = db.execute("SELECT 1 FROM attempts WHERE task_id=? AND status IN ('running','cancel_requested')",
                              (task_id,)).fetchone()
            if live:
                raise StateError("Previous attempt may still be running; reconcile before starting another")
            if self._unsettled(db, task_id):
                raise StateError("Uncertain action requires reconciliation")
            if db.execute("SELECT 1 FROM deps d JOIN tasks t ON t.id=d.depends_on "
                          "WHERE d.task_id=? AND t.status!='verified'", (task_id,)).fetchone():
                raise StateError("A dependency is not verified")
            db.execute("INSERT INTO attempts(id,task_id,revision,runtime,model,account,phase,status,created) "
                       "VALUES(?,?,?,?,?,?,?,'running',?)", (rid, task_id, task["revision"], runtime, model,
                                                               account, phase, _now()))
            role = db.execute("SELECT r.* FROM role_bindings b JOIN roles r ON r.id=b.role_id WHERE b.task_id=?",
                              (task_id,)).fetchone()
            if role:
                if role["archived"]:
                    raise StateError("Assigned role is archived")
                db.execute("INSERT INTO attempt_roles VALUES(?,?,?,?)", (rid, role["id"], role["version"],
                                                                        _pack(dict(role))))
            if session_id is not None:
                self._bind(db, self._one(db, "attempts", rid), session_id)
            db.execute("UPDATE tasks SET active_attempt=? WHERE id=?", (rid, task_id))
            self._update_task(db, task_id, "running")
            self._log(db, task["project_id"], task_id, rid, _uid(), "started", {"runtime": runtime, "model": model})
            return self._one(db, "attempts", rid)

    @staticmethod
    def _unsettled(db, task_id):
        return db.execute("SELECT 1 FROM actions WHERE task_id=? AND state IN ('pending','unknown') LIMIT 1",
                          (task_id,)).fetchone() is not None

    def set_status(self, task_id, status, *, expected_version=None):
        if status not in STATUSES or status in {"running", "verified"}:
            raise StateError("Use start_attempt or verify for this transition")
        with self._tx(True) as db:
            task = self._one(db, "tasks", task_id)
            if expected_version is not None and expected_version != task["version"]:
                raise StateError("Task version changed")
            old = task["status"]
            if old == status:
                return task
            if old in {"verified", "cancelled"}:
                raise StateError("Revise the task explicitly to reopen it")
            live = db.execute("SELECT 1 FROM attempts WHERE task_id=? AND status IN ('running','cancel_requested')",
                              (task_id,)).fetchone()
            if live and status in {"queued", "cancelled", "failed", "partial"}:
                raise StateError("Reconcile the active attempt before advancing")
            if status == "cancel_requested" and not live:
                status = "cancelled"
            self._update_task(db, task_id, status)
            self._log(db, task["project_id"], task_id, None, _uid(), "status", {"status": status})
            return self._one(db, "tasks", task_id)

    def cancel(self, task_id):
        """Mark a task tree for cancellation. Caller must signal live processes and report their actual exit."""
        with self._tx(True) as db:
            root = self._one(db, "tasks", task_id)
            targets = _rows(db.execute("WITH RECURSIVE tree(id) AS (VALUES (?) UNION ALL SELECT t.id FROM tasks t "
                                      "JOIN tree ON tree.id=t.parent_id) SELECT t.* FROM tasks t JOIN tree USING(id)",
                                      (task_id,)))
            pending = []
            for task in targets:
                if task["status"] in {"verified", "cancelled", "failed"}:
                    continue
                live = _rows(db.execute("SELECT id FROM attempts WHERE task_id=? AND status IN "
                                        "('running','cancel_requested')", (task["id"],)))
                status = "cancel_requested" if live else "cancelled"
                if status != task["status"]:
                    self._update_task(db, task["id"], status)
                    self._log(db, root["project_id"], task["id"], None, _uid(), "status", {"status": status})
                pending.extend(r["id"] for r in live)
            return pending

    def apply_event(self, attempt_id, event_id, kind, payload=None, *, seq=None):
        """Return journal cursor and projection result. Never execute tools described in a recorded event."""
        _key(event_id, "event ID")
        if kind not in EVENTS or kind in RESERVED:
            raise StateError("Unexpected worker event kind")
        if seq is not None:
            _int(seq, "sequence")
        payload = {} if payload is None else payload
        encoded = _pack(payload)
        with self._tx(True) as db:
            run = self._one(db, "attempts", attempt_id)
            task = self._one(db, "tasks", run["task_id"])
            old = db.execute("SELECT * FROM events WHERE attempt_id=? AND event_id=?",
                             (attempt_id, event_id)).fetchone()
            if old:
                if (old["kind"], old["payload"], old["seq"]) != (kind, encoded, seq):
                    raise StateError("Duplicate event ID has different content")
                return {"cursor": old["cursor"], "applied": False, "duplicate": True}
            current = task["active_attempt"] == attempt_id and run["revision"] == task["revision"]
            live = run["status"] in {"running", "cancel_requested"}
            interrupted = task["status"] in {"paused", "cancel_requested", "cancelled"}
            ordered = seq is None or seq > run["last_seq"]
            terminal = kind in {"finished", "error", "cancelled", "blocked"}
            # Late raw records remain available; an old attempt never overwrites a new attempt's result.
            significant = kind in IMPORTANT or kind == "session"
            apply = current and live and (ordered or significant) and not interrupted
            # Ambiguity belongs to the task even if a stale worker emitted it after cancellation.
            if kind == "action_unknown":
                action = _key(payload.get("action_id", event_id), "action ID")
                reason = _text(payload.get("reason") or "Worker reported no confirmed outcome", "reason")
                db.execute("INSERT INTO actions VALUES(?,?,?,?,?,?,?) ON CONFLICT(task_id,action_id) DO UPDATE "
                           "SET state='unknown',evidence=excluded.evidence,updated=excluded.updated "
                           "WHERE actions.state IN ('unknown','pending')",
                           (task["id"], action, attempt_id, "External action: " + action, "unknown", reason, _now()))
            pending_cancel = task["active_attempt"] == attempt_id and task["status"] == "cancel_requested"
            if kind == "session" and apply:
                self._bind(db, run, payload.get("session_id"))
            if kind == "blocked":
                target = payload.get("status", "waiting_user")
                if target not in WAIT:
                    raise StateError("Unknown waiting reason")
            elif kind == "finished":
                target = "partial"
            elif kind == "error":
                target = "failed"
            else:
                target = "cancelled"
            if terminal and live:
                db.execute("UPDATE attempts SET status=? WHERE id=?", (target, attempt_id))
                if pending_cancel:
                    # A newly supplied instruction can now be picked up without a second live worker.
                    self._update_task(db, task["id"], "queued" if run["revision"] != task["revision"] else "cancelled")
                    apply = True
                elif apply:
                    self._update_task(db, task["id"], target)
            if seq is not None and ordered:
                db.execute("UPDATE attempts SET last_seq=? WHERE id=?", (seq, attempt_id))
            cursor = self._log(db, task["project_id"], task["id"], attempt_id, event_id, kind, payload,
                               seq=seq, applied=apply,
                               important=(apply and kind in IMPORTANT) or kind in {"error", "action_unknown"})
            return {"cursor": cursor, "applied": apply, "duplicate": False}

    def finish_workflow(self, attempt_id, *, expected_plan, summary):
        """Commit the mechanical observation receipts, checkpoint and verification together."""
        with self._tx(True) as db:
            run = self._one(db, "attempts", attempt_id)
            task = self._one(db, "tasks", run["task_id"])
            self._expect_task_plan(db, task, expected_plan, required_mode="workflow")
            steps = expected_plan["node"]["workflow"]["steps"]
            actions = list(db.execute("SELECT * FROM actions WHERE attempt_id=?", (attempt_id,)))
            expected_ids = {f"workflow-{attempt_id}-{i}" for i in range(1, len(steps) + 1)}
            if (run["phase"] != "plan-workflow" or run["status"] != "running"
                    or task["active_attempt"] != attempt_id or task["status"] != "running"
                    or task["revision"] != run["revision"] or len(summary) != len(steps)
                    or {a["action_id"] for a in actions if a["state"] == "confirmed"} != expected_ids
                    or self._unsettled(db, task["id"])):
                raise StateError("The approved workflow does not have all current observation receipts.")
            state = {"output_excerpt": json.dumps(summary, ensure_ascii=False),
                     "workflow": expected_plan["node"]["workflow"]["digest"], "revision": run["revision"]}
            cursor = self._log(db, task["project_id"], task["id"], attempt_id, "workflow-finished", "finished",
                               {"text": "Local recipe checks completed.", "steps": len(summary)})
            db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?,?,?,?)",
                       (_uid(), attempt_id, task["id"], run["revision"], run["epoch"], cursor, _pack(state), _now()))
            self._log(db, task["project_id"], task["id"], None, _uid(), "verified",
                      {"workflow_checks": summary, "not_semantic_acceptance": True})
            db.execute("UPDATE attempts SET status='verified' WHERE id=?", (attempt_id,))
            self._update_task(db, task["id"], "verified")

    def verify(self, task_id, evidence, *, expected_revision=None, expected_plan=None):
        if isinstance(evidence, str):
            evidence = {"reference": _text(evidence, "evidence")}
        if not isinstance(evidence, dict) or not evidence or not any(evidence.values()):
            raise StateError("Verification requires supporting evidence")
        with self._tx(True) as db:
            task = self._one(db, "tasks", task_id)
            if expected_revision is not None and expected_revision != task["revision"]:
                raise StateError("Stale verification")
            if expected_plan is not None:
                self._expect_task_plan(db, task, expected_plan)
            if task["status"] != "partial" or self._unsettled(db, task_id):
                raise StateError("Current work is not ready for verification")
            self._log(db, task["project_id"], task_id, None, _uid(), "verified", evidence)
            self._update_task(db, task_id, "verified")
            return self._one(db, "tasks", task_id)

    def begin_action(self, attempt_id, action_id, description, *, expected_plan=None):
        """Reserve before any external side effect. Existing reservations are never a permit to replay."""
        action_id = _key(action_id, "action ID")
        description = _text(description, "action description")
        with self._tx(True) as db:
            run = self._one(db, "attempts", attempt_id)
            task = self._one(db, "tasks", run["task_id"])
            if run["phase"] == "plan-workflow" or expected_plan is not None:
                self._expect_task_plan(db, task, expected_plan,
                                       required_mode="workflow" if run["phase"] == "plan-workflow" else None)
            key = (task["id"], action_id)
            old = db.execute("SELECT * FROM actions WHERE task_id=? AND action_id=?", key).fetchone()
            if old:
                if old["description"] != description:
                    raise StateError("Action ID already assigned to different operation")
                return {**dict(old), "should_execute": False}
            if (run["status"] != "running" or task["status"] != "running" or run["revision"] != task["revision"]
                    or task["active_attempt"] != attempt_id):
                raise StateError("Action not permitted for inactive attempt")
            db.execute("INSERT INTO actions VALUES(?,?,?,?,?,?,?)",
                       (*key, attempt_id, description, "pending", "", _now()))
            return {"task_id": task["id"], "action_id": action_id, "attempt_id": attempt_id,
                    "state": "pending", "should_execute": True}

    def reconcile_action(self, task_id, action_id, state, evidence):
        if state not in {"unknown", "confirmed", "not_applied"}:
            raise StateError("Invalid action result")
        evidence = _text(evidence, "observed action evidence")
        with self._tx(True) as db:
            task = self._one(db, "tasks", task_id)
            row = db.execute("SELECT * FROM actions WHERE task_id=? AND action_id=?", (task_id, action_id)).fetchone()
            if row is None:
                raise KeyError("Unknown action")
            if row["state"] in {"confirmed", "not_applied"}:
                if row["state"] != state:
                    raise StateError("Already reconciled action")
                return dict(row)
            db.execute("UPDATE actions SET state=?,evidence=?,updated=? WHERE task_id=? AND action_id=?",
                       (state, evidence, _now(), task_id, action_id))
            self._log(db, task["project_id"], task_id, row["attempt_id"], _uid(),
                      "action_unknown" if state == "unknown" else "action_result",
                      {"action_id": action_id, "state": state, "evidence": evidence})
            return dict(db.execute("SELECT * FROM actions WHERE task_id=? AND action_id=?",
                                   (task_id, action_id)).fetchone())

    def unresolved_actions(self, task_id):
        with self._tx() as db:
            self._one(db, "tasks", task_id)
            return _rows(db.execute("SELECT * FROM actions WHERE task_id=? AND state IN ('pending','unknown') "
                                    "ORDER BY updated,action_id", (task_id,)))

    def checkpoint(self, attempt_id, state, *, cursor=None, expected_revision=None, expected_version=None):
        """Atomically associate the observed revision and journal cursor with the versioned handoff state."""
        encoded = _pack(state)
        with self._tx(True) as db:
            run = self._one(db, "attempts", attempt_id)
            task = self._one(db, "tasks", run["task_id"])
            if (task["active_attempt"] != attempt_id or task["revision"] != run["revision"]
                    or expected_revision is not None and expected_revision != task["revision"]
                    or expected_version is not None and expected_version != task["version"]):
                raise StateError("Stale checkpoint")
            last = db.execute("SELECT COALESCE(MAX(cursor),0) FROM events WHERE project_id=? AND task_id=?",
                              (task["project_id"], task["id"])).fetchone()[0]
            # Only advance the cursor to an event acknowledged by the consumer, never implicitly past new events.
            cursor = 0 if cursor is None else _int(cursor, "cursor")
            if cursor and not db.execute("SELECT 1 FROM events WHERE project_id=? AND task_id=? AND cursor=?",
                                         (task["project_id"], task["id"], cursor)).fetchone():
                raise StateError("Cursor does not belong to this task")
            old = db.execute("SELECT MAX(cursor) FROM checkpoints WHERE task_id=?", (task["id"],)).fetchone()[0]
            if cursor > last or old is not None and old > cursor:
                raise StateError("Checkpoint cursor may not go backwards")
            checkpoint_id = _uid()
            db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?,?,?,?)",
                       (checkpoint_id, attempt_id, task["id"], task["revision"], run["epoch"], cursor, encoded, _now()))
            self._log(db, task["project_id"], task["id"], None, _uid(), "checkpoint",
                      {"id": checkpoint_id, "cursor": cursor, "revision": task["revision"]}, important=False)
            return _decode(self._one(db, "checkpoints", checkpoint_id), "state")

    def latest_checkpoint(self, task_id):
        with self._tx() as db:
            self._one(db, "tasks", task_id)
            row = db.execute("SELECT * FROM checkpoints WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                             (task_id,)).fetchone()
            return _decode(row, "state") if row else None

    def invalidate_context(self, attempt_id):
        """Compression or uncertain recovery invalidates local retention claims; earlier audit records remain."""
        with self._tx(True) as db:
            self._one(db, "attempts", attempt_id)
            db.execute("UPDATE attempts SET epoch=epoch+1 WHERE id=?", (attempt_id,))
            return self._one(db, "attempts", attempt_id)["epoch"]

    def save_read(self, attempt_id, source, version, fragment="*", *, scope="project", retention="retained"):
        for value, label in ((source, "source"), (version, "source version"), (fragment, "fragment"), (scope, "scope")):
            _text(value, label, 2048)
        if retention not in {"retained", "summary", "reference", "unknown"}:
            raise StateError("Invalid retention")
        with self._tx(True) as db:
            run = self._one(db, "attempts", attempt_id)
            db.execute("INSERT INTO reads VALUES(?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET retention=excluded.retention",
                       (attempt_id, run["epoch"], source, version, fragment, scope, retention))

    def read_needed(self, attempt_id, source, version, fragment="*", *, scope="project"):
        with self._tx() as db:
            run = self._one(db, "attempts", attempt_id)
            return db.execute("SELECT 1 FROM reads WHERE attempt_id=? AND epoch=? AND source=? AND version=? "
                              "AND fragment IN (?, '*') AND scope=? AND retention='retained'",
                              (attempt_id, run["epoch"], source, version, fragment, scope)).fetchone() is None

    def recovery(self):
        """Introspection only. Never spawn replacement workers or replay ambiguous actions on startup."""
        with self._tx() as db:
            live = _rows(db.execute("SELECT * FROM attempts WHERE status IN ('running','cancel_requested') "
                                    "ORDER BY created,id"))
            actions = _rows(db.execute("SELECT * FROM actions WHERE state IN ('pending','unknown') "
                                       "ORDER BY updated,task_id,action_id"))
            return {"attempts": live, "actions": actions}

    @staticmethod
    def _inherited_cursor(db, run):
        if run["epoch"] != 0 or not all(run[k] for k in ("account", "model", "session_id")):
            return None
        # Only the most recent matching attempt is eligible. An unacknowledged resend cannot inherit an older cursor.
        prior = db.execute(
            "SELECT a.status,i.cursor FROM attempts a LEFT JOIN injections i ON i.attempt_id=a.id AND i.epoch=a.epoch "
            "WHERE a.task_id=? AND a.runtime=? AND a.account=? AND a.model=? AND a.session_id=? AND a.phase=? "
            "AND a.revision=? AND a.rowid<(SELECT rowid FROM attempts WHERE id=?) ORDER BY a.rowid DESC LIMIT 1",
            (run["task_id"], run["runtime"], run["account"], run["model"], run["session_id"], run["phase"],
             run["revision"], run["id"]),
        ).fetchone()
        return prior["cursor"] if prior is not None and prior["status"] == "partial" else None

    def prepare_context(self, attempt_id, *, identity="", limit=50, inherit=False):
        """Build a scoped proposal for the next prompt; acknowledgment happens only after confirmed consumption.

        Reading the same proposal is harmless. The coordinator serializes backend sends per explicit session;
        an ambiguous send must be reconciled, not blindly repeated. This cursor describes *outer* injection only.
        """
        if not 1 <= _int(limit, "limit") <= 500:
            raise StateError("Limit must be between 1 and 500")
        with self._tx() as db:
            run = self._one(db, "attempts", attempt_id)
            task = self._one(db, "tasks", run["task_id"])
            if task["active_attempt"] != attempt_id or task["revision"] != run["revision"]:
                raise StateError("Attempt has been superseded")
            previous = db.execute("SELECT cursor FROM injections WHERE attempt_id=? AND epoch=?",
                                  (attempt_id, run["epoch"])).fetchone()
            first = previous is None
            inherited = self._inherited_cursor(db, run) if inherit and first else None
            cp = db.execute("SELECT * FROM checkpoints WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
                            (task["id"],)).fetchone()
            # A stale checkpoint remains a located historical source, not authoritative new instructions.
            valid_cp = cp is not None and cp["revision"] == task["revision"]
            start = (cp["cursor"] if valid_cp else 0) if first else previous["cursor"]
            if inherited is not None:
                start = inherited
            selected = list(db.execute("SELECT * FROM events WHERE task_id=? AND cursor>? AND important=1 "
                                       "AND (applied=1 OR kind='action_unknown') ORDER BY cursor LIMIT ?",
                                       (task["id"], start, limit + 1)))
            events = []
            for row in selected[:limit]:
                event = _decode(row)
                if event["kind"] == "instruction" and event["payload"]["revision"] < task["revision"]:
                    continue
                events.append(event)
            # Advance over filtered historical rows as well. Do not skip any eligible, unconsumed future row.
            end = selected[min(limit, len(selected))-1]["cursor"] if selected else start
            out = {"attempt_id": attempt_id, "epoch": run["epoch"], "revision": task["revision"],
                   "base_cursor": None if first else start, "cursor": end, "events": events,
                   "has_more": len(selected) > limit, "session_id": run["session_id"],
                   "inherited": inherited is not None}
            if first and inherited is None:
                out["baseline"] = {"identity": identity, "project_id": task["project_id"], "task_id": task["id"],
                                   "title": task["title"], "instruction": task["instruction"],
                                   "checkpoint": _decode(cp, "state") if valid_cp else None,
                                   "historical_checkpoint": cp["id"] if cp and not valid_cp else None}
            return out

    def ack_context(self, proposal):
        """Compare-and-set the outer context cursor of the exact attempt and epoch after dispatch."""
        aid, epoch = proposal["attempt_id"], _int(proposal["epoch"], "epoch")
        base, end = proposal["base_cursor"], _int(proposal["cursor"], "cursor")
        with self._tx(True) as db:
            run = self._one(db, "attempts", aid)
            task = self._one(db, "tasks", run["task_id"])
            if (run["epoch"] != epoch or task["revision"] != proposal["revision"]
                    or task["active_attempt"] != aid or run["revision"] != task["revision"]):
                raise StateError("Stale context proposal")
            if end and not db.execute("SELECT 1 FROM events WHERE task_id=? AND cursor=?",
                                      (task["id"], end)).fetchone():
                raise StateError("Cursor does not belong to task")
            old = db.execute("SELECT cursor FROM injections WHERE attempt_id=? AND epoch=?", (aid, epoch)).fetchone()
            if (old["cursor"] if old else None) != base or base is not None and end < base:
                raise StateError("Another turn has advanced this context")
            db.execute("INSERT INTO injections VALUES(?,?,?) ON CONFLICT DO UPDATE SET cursor=excluded.cursor",
                       (aid, epoch, end))

    def create_role(self, project_id, name, *, kind="fixed", task_id=None, description="", preferred_runtime=None,
                    preferred_model=None, quality="", memory_ref=None, role_id=None):
        """Persist a reusable template, or a single-task role. This never allocates a worker."""
        if kind not in {"fixed", "temporary"} or (kind == "temporary") != (task_id is not None):
            raise StateError("Only temporary roles must specify their task")
        fields = self._role_fields({"name": name, "description": description, "preferred_runtime": preferred_runtime,
                                    "preferred_model": preferred_model, "quality": quality, "memory_ref": memory_ref})
        rid = _uid(role_id)
        with self._tx(True) as db:
            self._one(db, "projects", project_id)
            if task_id and self._one(db, "tasks", task_id)["project_id"] != project_id:
                raise StateError("Role belongs to another project")
            same = db.execute("SELECT * FROM roles WHERE id=?", (rid,)).fetchone()
            if same:
                if (same["project_id"], same["task_id"], same["kind"]) != (project_id, task_id, kind) or any(
                    same[k] != value for k, value in fields.items()
                ):
                    raise StateError("Role ID already assigned")
                return dict(same)
            db.execute("INSERT INTO roles(id,project_id,task_id,kind,name,description,preferred_runtime,"
                       "preferred_model,quality,memory_ref,version,archived,created) VALUES(?,?,?,?,?,?,?,?,?,?,1,0,?)",
                       (rid, project_id, task_id, kind, fields["name"], fields["description"],
                        fields["preferred_runtime"], fields["preferred_model"], fields["quality"],
                        fields["memory_ref"], _now()))
            if task_id is not None:
                self._assign(db, task_id, rid, None)
            return self._one(db, "roles", rid)

    @staticmethod
    def _role_fields(values):
        allowed = {"name", "description", "preferred_runtime", "preferred_model", "quality", "memory_ref"}
        if not values or not values.keys() <= allowed:
            raise StateError("Unknown or empty role update")
        for key, value in values.items():
            if key in {"preferred_runtime", "preferred_model", "memory_ref"} and value is None:
                continue
            if key in {"description", "quality"} and value == "":
                continue
            _text(value, key, 4096 if key in {"description", "quality", "memory_ref"} else 512)
        return values

    def list_roles(self, project_id, *, include_archived=False):
        with self._tx() as db:
            self._one(db, "projects", project_id)
            sql = "SELECT * FROM roles WHERE project_id=?"
            sql += "" if include_archived else " AND archived=0"
            return _rows(db.execute(sql + " ORDER BY created,id", (project_id,)))

    def get_role(self, role_id):
        with self._tx() as db:
            return self._one(db, "roles", role_id)

    def update_role(self, role_id, *, expected_version, **changes):
        fields = self._role_fields(changes)
        with self._tx(True) as db:
            row = self._one(db, "roles", role_id)
            if row["archived"] or row["version"] != _int(expected_version, "role version"):
                raise StateError("Role archived or version changed")
            assignment = ",".join(key + "=?" for key in fields)
            db.execute("UPDATE roles SET " + assignment + ",version=version+1 WHERE id=?", (*fields.values(), role_id))
            if "name" in fields:
                db.execute("UPDATE tasks SET role=?,version=version+1,updated=? WHERE id IN "
                           "(SELECT task_id FROM role_bindings WHERE role_id=?)", (fields["name"], _now(), role_id))
            return self._one(db, "roles", role_id)

    def _assign(self, db, task_id, role_id, expected_version):
        task = self._one(db, "tasks", task_id)
        if expected_version is not None and task["version"] != expected_version:
            raise StateError("Task version changed")
        if task["status"] in {"running", "cancel_requested", "cancelled", "verified"}:
            raise StateError("Cannot change the role of an active or closed task")
        label = None
        if role_id is None:
            db.execute("DELETE FROM role_bindings WHERE task_id=?", (task_id,))
        else:
            role = self._one(db, "roles", role_id)
            if (role["project_id"] != task["project_id"] or role["archived"]
                    or role["task_id"] is not None and role["task_id"] != task_id):
                raise StateError("Role out of scope or archived")
            label = role["name"]
            db.execute("INSERT INTO role_bindings VALUES(?,?) ON CONFLICT(task_id) "
                       "DO UPDATE SET role_id=excluded.role_id", (task_id, role_id))
        db.execute("UPDATE tasks SET role=?,version=version+1,updated=? WHERE id=?", (label, _now(), task_id))
        self._log(db, task["project_id"], task_id, None, _uid(), "decision", {"role_id": role_id, "name": label})
        return {**self._one(db, "tasks", task_id), "role_id": role_id}

    def assign_role(self, task_id, role_id, *, expected_version=None):
        with self._tx(True) as db:
            return self._assign(db, task_id, role_id, expected_version)

    def archive_role(self, role_id, *, expected_version=None):
        with self._tx(True) as db:
            role = self._one(db, "roles", role_id)
            if expected_version is not None and role["version"] != expected_version:
                raise StateError("Role version changed")
            db.execute("UPDATE roles SET archived=1,version=version+1 WHERE id=? AND archived=0", (role_id,))
            return self._one(db, "roles", role_id)

    def promote_role(self, role_id, *, name=None):
        role = self.get_role(role_id)
        if role["kind"] != "temporary":
            raise StateError("Only a temporary role can be promoted")
        return self.create_role(role["project_id"], name or role["name"], kind="fixed",
                                description=role["description"], preferred_runtime=role["preferred_runtime"],
                                preferred_model=role["preferred_model"], quality=role["quality"],
                                memory_ref=role["memory_ref"])

    def set_priority(self, task_id, priority, *, expected_version=None):
        priority = _int(priority, "priority")
        with self._tx(True) as db:
            task = self._one(db, "tasks", task_id)
            if expected_version is not None and task["version"] != expected_version:
                raise StateError("Task version changed")
            db.execute("UPDATE tasks SET priority=?,version=version+1,updated=? WHERE id=?",
                       (priority, _now(), task_id))
            self._log(db, task["project_id"], task_id, None, _uid(), "decision", {"priority": priority})
            return self._one(db, "tasks", task_id)

    def attempt_role(self, attempt_id):
        """The exact role profile at dispatch, independent of later template edits or archival."""
        with self._tx() as db:
            self._one(db, "attempts", attempt_id)
            row = db.execute("SELECT snapshot FROM attempt_roles WHERE attempt_id=?", (attempt_id,)).fetchone()
            return json.loads(row["snapshot"]) if row else None

    def reconcile_stopped(self, attempt_id, *, outcome, evidence, effects_known):
        """Record an operator's confirmed stopped worker; caller must reject a still-attached live handle.

        This neither sends signals nor retries a command. Known effects do not clear previously reserved actions.
        """
        evidence = _text(evidence, "independent evidence that the process stopped")
        if outcome not in {"partial", "failed", "cancelled"} or type(effects_known) is not bool:
            raise StateError("Specify partial, failed, or cancelled and whether side effects were inspected")
        payload = {"outcome": outcome, "evidence": evidence, "effects_known": effects_known}
        with self._tx(True) as db:
            run = self._one(db, "attempts", attempt_id)
            task = self._one(db, "tasks", run["task_id"])
            key = "operator-stopped:" + attempt_id
            old = db.execute("SELECT payload FROM events WHERE attempt_id=? AND event_id=?",
                             (attempt_id, key)).fetchone()
            if old:
                if json.loads(old["payload"]) != payload:
                    raise StateError("Stopped-worker reconciliation already recorded")
                return run
            if run["status"] not in {"running", "cancel_requested"}:
                raise StateError("Attempt is already stopped")
            if not effects_known:
                action = "inspect-stopped:" + attempt_id
                db.execute("INSERT OR IGNORE INTO actions VALUES(?,?,?,?,?,?,?)",
                           (task["id"], action, attempt_id, "Check the stopped worker's effects", "unknown",
                            evidence, _now()))
                self._log(db, task["project_id"], task["id"], attempt_id, _uid(), "action_unknown",
                          {"action_id": action, "reason": "Inspect the interrupted task before retrying"})
            db.execute("UPDATE attempts SET status=? WHERE id=?", (outcome, attempt_id))
            if task["active_attempt"] == attempt_id and task["status"] != "paused":
                if task["status"] == "cancel_requested":
                    target = "queued" if task["revision"] != run["revision"] else "cancelled"
                else:
                    target = outcome if task["revision"] == run["revision"] else "queued"
                self._update_task(db, task["id"], target)
            self._log(db, task["project_id"], task["id"], attempt_id, key, "decision", payload)
            return self._one(db, "attempts", attempt_id)

    @staticmethod
    def _origin(db, project_id, origin_task_id):
        if origin_task_id is None:
            return None
        _key(origin_task_id, "plan origin")
        origin = db.execute("SELECT revision,status FROM tasks WHERE id=? AND project_id=?",
                            (origin_task_id, project_id)).fetchone()
        if origin is None or origin["status"] in {"cancel_requested", "cancelled"}:
            raise StateError("Plan origin is outside this project or was cancelled")
        return origin["revision"]

    @staticmethod
    def _plan_roles(db, project_id, nodes):
        refs = sorted({n["role_id"] for n in nodes if n["role_id"] is not None})
        roles = {}
        for ref in refs:
            role = db.execute("SELECT id,name,version FROM roles WHERE id=? AND project_id=? "
                              "AND kind='fixed' AND task_id IS NULL AND archived=0", (ref, project_id)).fetchone()
            if role is None:
                raise StateError("Plan role is not an active fixed role in this project")
            roles[ref] = dict(role)
        return roles

    @staticmethod
    def _save_plan_revision(db, plan, title, nodes, roles, origin_revision, revision, now):
        body = {"title": title, "nodes": nodes, "role_versions": {k: v["version"] for k, v in roles.items()},
                "origin_revision": origin_revision}
        encoded = _pack(body)
        if len(encoded.encode("utf-8")) > PLAN_SIZE:
            raise StateError("Plan exceeds the bounded review size")
        fingerprint = {"id": plan["id"], "project_id": plan["project_id"], "origin_task_id": plan["origin_task_id"],
                       "workspace": plan["workspace"], "direct": bool(plan["direct"]), "revision": revision, **body}
        digest = hashlib.sha256(_pack(fingerprint).encode("utf-8")).hexdigest()
        db.execute("INSERT INTO plan_revisions VALUES(?,?,?,?,?)", (plan["id"], revision, digest, encoded, now))
        return digest

    def _plan(self, db, plan_id, revision=None):
        root = self._one(db, "plans", plan_id)
        current = root["revision"]
        version = current if revision is None else _int(revision, "plan revision")
        doc = db.execute("SELECT * FROM plan_revisions WHERE plan_id=? AND revision=?", (plan_id, version)).fetchone()
        if doc is None:
            raise KeyError("Unknown plan revision")
        task_ids = {r["node_id"]: r["task_id"] for r in db.execute(
            "SELECT node_id,task_id FROM plan_tasks WHERE plan_id=? AND revision=? ORDER BY node_id", (plan_id, version)
        )}
        result = {**root, **json.loads(doc["body"]), "revision": version, "digest": doc["digest"],
                  "revision_created": doc["created"], "task_ids": task_ids,
                  "dispatch_options": {"workspace": root["workspace"], "direct": bool(root["direct"])}}
        if version != current:
            result.update(status="superseded", review_note=None, reviewed=None)
        return result

    def _log_plan(self, db, plan):
        self._log(db, plan["project_id"], plan["origin_task_id"], None, _uid(), "decision", {
            "plan_id": plan["id"], "title": plan["title"], "status": plan["status"],
            "revision": plan["revision"], "digest": plan["digest"], "task_ids": plan["task_ids"],
        })

    def create_plan(self, project_id, title, nodes, *, plan_id=None, origin_task_id=None,
                    dispatch_options=None, expected_origin_revision=None):
        """Save an inert, bounded proposal. Its roles and source revision are part of the review digest."""
        pid, title, nodes = _uid(plan_id), _text(title, "plan title", 500), _plan_nodes(nodes)
        options = {} if dispatch_options is None else dispatch_options
        if not isinstance(options, dict) or options.keys() - {"workspace", "direct"}:
            raise StateError("Unknown plan dispatch option")
        workspace = _workspace(options.get("workspace", "."))
        direct = options.get("direct", False)
        if type(direct) is not bool:
            raise StateError("Direct after display must be explicitly boolean")
        if expected_origin_revision is not None:
            _int(expected_origin_revision, "origin revision")
        with self._tx(True) as db:
            self._one(db, "projects", project_id)
            if db.execute("SELECT 1 FROM plans WHERE id=?", (pid,)).fetchone():
                first = self._plan(db, pid, 1)
                identity = (first["project_id"], first["origin_task_id"], first["workspace"], bool(first["direct"]))
                if (identity != (project_id, origin_task_id, workspace, direct) or first["title"] != title
                        or first["nodes"] != nodes or (expected_origin_revision is not None
                                                     and expected_origin_revision != first["origin_revision"])):
                    raise StateError("Plan ID already assigned to another proposal")
                return self._plan(db, pid)
            origin = self._origin(db, project_id, origin_task_id)
            if expected_origin_revision is not None and expected_origin_revision != origin:
                raise StateError("Origin task revision changed before proposal")
            roles = self._plan_roles(db, project_id, nodes)
            now = _now()
            db.execute("INSERT INTO plans VALUES(?,?,?,?,'pending',1,?,?,NULL,NULL,?)",
                       (pid, project_id, origin_task_id, workspace, now, now, int(direct)))
            root = self._one(db, "plans", pid)
            self._save_plan_revision(db, root, title, nodes, roles, origin, 1, now)
            plan = self._plan(db, pid)
            self._log_plan(db, plan)
            return plan

    def get_plan(self, plan_id, *, revision=None):
        with self._tx() as db:
            return self._plan(db, plan_id, revision)

    def list_plans(self, project_id, *, status=None, limit=50):
        if status is not None and status not in PLAN_STATUSES:
            raise StateError("Invalid plan status")
        if not 1 <= _int(limit, "plan list limit") <= 100:
            raise StateError("Plan list limit must be between 1 and 100")
        with self._tx() as db:
            self._one(db, "projects", project_id)
            args = (project_id, limit) if status is None else (project_id, status, limit)
            query = "SELECT id FROM plans WHERE project_id=?" + ("" if status is None else " AND status=?")
            selected = db.execute(query + " ORDER BY updated DESC,id LIMIT ?", args).fetchall()
            return [self._plan(db, row["id"]) for row in selected]

    @staticmethod
    def _expect_plan(plan, revision, digest):
        if plan["revision"] != _int(revision, "plan revision") or plan["digest"] != digest:
            raise StateError("Plan changed; review the latest revision and digest")

    def revise_plan(self, plan_id, title, nodes, *, expected_revision, expected_digest):
        title, nodes = _text(title, "plan title", 500), _plan_nodes(nodes)
        with self._tx(True) as db:
            plan = self._plan(db, plan_id)
            self._expect_plan(plan, expected_revision, expected_digest)
            if plan["status"] != "pending":
                raise StateError("Reviewed plans are immutable")
            project = plan["project_id"]
            origin = self._origin(db, project, plan["origin_task_id"])
            roles = self._plan_roles(db, project, nodes)
            versions = {k: v["version"] for k, v in roles.items()}
            if (title, nodes, versions, origin) == (plan["title"], plan["nodes"], plan["role_versions"],
                                                   plan["origin_revision"]):
                return plan
            version, now = plan["revision"] + 1, _now()
            self._save_plan_revision(db, plan, title, nodes, roles, origin, version, now)
            db.execute("UPDATE plans SET revision=?,updated=? WHERE id=?", (version, now, plan_id))
            plan = self._plan(db, plan_id)
            self._log_plan(db, plan)
            return plan

    def _materialize_plan(self, db, plan, roles, now):
        nodes = {node["id"]: node for node in plan["nodes"]}
        ancestry = {nid: (n["parent_id"],) if n["parent_id"] is not None else () for nid, n in nodes.items()}
        ids = {nid: _uid() for nid in nodes}
        for nid in _ordered_nodes(ancestry, "hierarchy"):
            node = nodes[nid]
            rid, tid = node["role_id"], ids[nid]
            label = roles[rid]["name"] if rid is not None else None
            db.execute(
                "INSERT INTO tasks(id,project_id,parent_id,title,role,status,priority,instruction,created,updated) "
                "VALUES(?,?,?,?,?,'queued',?,?,?,?)",
                (tid, plan["project_id"], ids.get(node["parent_id"]), node["title"], label,
                 node["priority"], node["instruction"], now, now),
            )
            if rid is not None:
                db.execute("INSERT INTO role_bindings VALUES(?,?)", (tid, rid))
            db.execute("INSERT INTO plan_tasks VALUES(?,?,?,?)", (plan["id"], plan["revision"], nid, tid))
            self._log(db, plan["project_id"], tid, None, _uid(), "status",
                      {"status": "queued", "plan_id": plan["id"], "node_id": nid, "mode": node["mode"]})
        db.executemany("INSERT INTO deps VALUES(?,?)",
                       ((ids[nid], ids[dep]) for nid, node in nodes.items() for dep in node["depends_on"]))

    def review_plan(self, plan_id, decision, *, expected_revision, expected_digest, note=""):
        """Record exactly one decision, materializing approved task nodes and edges in the same transaction."""
        if decision not in ("approved", "rejected"):
            raise StateError("Review must be approved or rejected")
        if note != "":
            _text(note, "plan review note", 2048)
        with self._tx(True) as db:
            plan = self._plan(db, plan_id)
            self._expect_plan(plan, expected_revision, expected_digest)
            if plan["status"] != "pending":
                if plan["status"] == decision and plan["review_note"] == note:
                    return plan
                raise StateError("Plan has already been reviewed")
            now = _now()
            if decision == "approved":
                project = plan["project_id"]
                if self._origin(db, project, plan["origin_task_id"]) != plan["origin_revision"]:
                    raise StateError("Origin task changed; review a new plan revision")
                roles = self._plan_roles(db, project, plan["nodes"])
                if {k: r["version"] for k, r in roles.items()} != plan["role_versions"]:
                    raise StateError("A plan role changed; review a new plan revision")
                self._materialize_plan(db, plan, roles, now)
            db.execute("UPDATE plans SET status=?,review_note=?,reviewed=?,updated=? WHERE id=?",
                       (decision, note, now, now, plan_id))
            plan = self._plan(db, plan_id)
            self._log_plan(db, plan)
            return plan

    def _plan_for_task(self, db, task):
        tid = task["id"]
        link = db.execute("SELECT * FROM plan_tasks WHERE task_id=?", (tid,)).fetchone()
        if link is None:
            return None
        plan = self._plan(db, link["plan_id"], link["revision"])
        node = next(node for node in plan["nodes"] if node["id"] == link["node_id"])
        role = db.execute("SELECT r.id,r.version,r.archived,r.kind,r.project_id FROM role_bindings b "
                          "JOIN roles r ON r.id=b.role_id WHERE b.task_id=?", (tid,)).fetchone()
        rid = node["role_id"]
        expected_version = plan["role_versions"].get(rid)
        actual = set(r[0] for r in db.execute("SELECT depends_on FROM deps WHERE task_id=?", (tid,)))
        expected = {plan["task_ids"][dep] for dep in node["depends_on"]}
        try:
            origin_current = self._origin(db, plan["project_id"], plan["origin_task_id"]) == plan["origin_revision"]
        except StateError:
            origin_current = False
        role_current = (role is None) if rid is None else (
            role is not None and not role["archived"] and
            (role["id"], role["version"], role["kind"], role["project_id"]) ==
            (rid, expected_version, "fixed", task["project_id"])
        )
        matches = (plan["status"] == "approved" and origin_current and role_current and expected == actual
                   and task["project_id"] == plan["project_id"] and task["revision"] == 1
                   and task["title"] == node["title"] and task["instruction"] == node["instruction"]
                   and task["parent_id"] == plan["task_ids"].get(node["parent_id"]))
        return {"task_id": tid, "plan_id": plan["id"], "project_id": plan["project_id"],
                "node_id": node["id"], "node": node, "revision": plan["revision"], "digest": plan["digest"],
                "origin_task_id": plan["origin_task_id"], "origin_revision": plan["origin_revision"],
                "role_version": expected_version, "matches": matches, "workspace": plan["workspace"],
                "dispatch_options": plan["dispatch_options"]}

    def get_plan_for_task(self, task_id):
        """Return exact approval scope, not permission for commands, tools, or other external effects."""
        with self._tx() as db:
            return self._plan_for_task(db, self._one(db, "tasks", task_id))

    def _expect_task_plan(self, db, task, expected, *, required_mode=None):
        scope = self._plan_for_task(db, task)
        if (not isinstance(expected, dict) or scope is None or scope != expected or not scope["matches"]
                or required_mode and scope["node"]["mode"] != required_mode):
            raise StateError("Task does not match an approved current plan task")
        rows = db.execute("SELECT t.* FROM deps d JOIN tasks t ON t.id=d.depends_on WHERE d.task_id=?", (task["id"],))
        for row in rows:
            dependency = self._plan_for_task(db, dict(row))
            if dependency is None or not dependency["matches"]:
                raise StateError("A dependency no longer matches this plan")
