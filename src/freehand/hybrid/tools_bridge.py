"""Opt-in local Cua/Ego commands and durable fencing for a single-host workbench.

Discovery never launches a program. Paths to trusted, already installed binaries are supplied
by the desktop operator, not by a task or a web request. No installer, arbitrary script, MCP
method, OS permission grant, profile/account switch or driver daemon management is exposed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit

CUA_DOC = "https://cua.ai/docs/cua-driver/reference/cli"
EGO_DOC = "https://github.com/citrolabs/ego-lite/tree/main/package/ego-browser/skill-body"
BINARIES = {"cua": "cua-driver", "ego": "ego-browser"}
# name: (mutating, description, required argument names)
_CATALOG = {
    "cua.status": (False, "Check local driver status; does not grant macOS permissions.", ()),
    "cua.permissions": (False, "Read the existing OS permission status.", ()),
    "cua.windows": (False, "List windows for one named application; never list all windows.", ("app",)),
    "cua.window": (False, "Observe the exact pid/window pinned to this desktop lease.", ()),
    "cua.screenshot": (False, "Capture a PNG of the pinned window into the private artifact directory.", ()),
    "cua.click": (True, "Click window pixels after inspecting this lease's fresh window snapshot.",
                  ("observation", "x", "y")),
    "ego.create_space": (True, "Create one new named task Space in the explicitly selected Profile.", ()),
    "ego.snapshot": (False, "Observe an existing, agent-owned Page in the named Space and Profile.", ()),
    "ego.screenshot": (False, "Capture a PNG of the named Page into the private artifact directory.", ()),
    "ego.navigate": (True, "Navigate the designated Page to an explicit HTTP(S) URL.", ("url",)),
    "ego.click": (True, "Click one ref from the lease's latest Page snapshot.", ("observation", "ref")),
}

# sqlite tables are private to this optional component; no migration of Freehand upstream stores.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS fh_tool_lease(
  id TEXT PRIMARY KEY, owner TEXT NOT NULL, scope TEXT NOT NULL, state TEXT NOT NULL,
  observation TEXT, observed_at REAL);
CREATE TABLE IF NOT EXISTS fh_tool_hold(scope TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS fh_tool_action(
  id TEXT PRIMARY KEY, lease TEXT NOT NULL, name TEXT NOT NULL, digest TEXT NOT NULL,
  state TEXT NOT NULL, evidence TEXT, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS fh_tool_action_inflight ON fh_tool_action(state,lease);
CREATE TABLE IF NOT EXISTS fh_tool_artifact(
  action TEXT PRIMARY KEY, path TEXT NOT NULL, bytes INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fh_tool_image(
  action TEXT PRIMARY KEY, path TEXT NOT NULL, bytes INTEGER NOT NULL);
"""
_UNRESOLVED = ("dispatching", "sent_unverified", "unknown")


class ToolBlocked(ValueError):
    """A request was refused before dispatch, or requires explicit state verification."""


def tool_catalog(query=""):
    folded = query.casefold()
    return [{"name": name, "description": desc, "mutating": mutates, "availability": "unverified"}
            for name, (mutates, desc, _) in _CATALOG.items() if folded in f"{name} {desc}".casefold()]


def tool_help(name):
    if name not in _CATALOG:
        raise ToolBlocked("unknown tool")
    mutates, desc, args = _CATALOG[name]
    return {"name": name, "description": desc, "required": list(args), "mutating": mutates,
            "source": CUA_DOC if name.startswith("cua.") else EGO_DOC, "catalog_version": 1}


def _text(value, name, limit=160):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ToolBlocked(f"invalid {name}")
    return value


def _positive(value):
    return type(value) is int and 0 < value <= 2**31 - 1


@dataclass(frozen=True)
class Scope:
    host: str
    display: str | None = None
    profile: str | None = None
    space: str | None = None
    page: str | None = None
    pid: int | None = None
    window_id: int | None = None
    profile_wide: bool = False

    def __post_init__(self):
        _text(self.host, "host")
        for value in (self.display, self.profile, self.space, self.page):
            if value is not None:
                _text(value, "scope")
        if type(self.profile_wide) is not bool or (self.profile_wide and self.profile is None):
            raise ToolBlocked("profile_wide requires a browser Profile")
        if self.display is not None:
            if any(i is not None for i in (self.profile, self.space, self.page)):
                raise ToolBlocked("choose desktop or browser scope")
            if (self.pid is None) != (self.window_id is None):
                raise ToolBlocked("pin both pid and window_id")
            if self.pid is not None and (not _positive(self.pid) or not _positive(self.window_id)):
                raise ToolBlocked("invalid pid/window_id")
        elif self.profile is None or self.pid is not None or self.window_id is not None:
            raise ToolBlocked("browser scope needs a Profile")
        if self.page is not None and (self.space is None or not re.fullmatch(r"p[1-9][0-9]{0,7}", self.page)):
            raise ToolBlocked("page must be a label in a specific Space")

    def conflicts(self, other):
        if self.host != other.host:
            return False
        # Without a verified native-window ↔ browser-Page mapping, two drivers cannot
        # safely operate on the same desktop. Mouse, keyboard and focus can cross displays.
        if self.display is not None or other.display is not None:
            return True
        if self.profile != other.profile:
            return False
        # Opt into this stronger lease for a Page interaction that can change login/cookie state.
        if self.profile_wide or other.profile_wide or self.space is None or other.space is None:
            return True
        return self.space == other.space and (self.page is None or other.page is None or self.page == other.page)


def _scope(encoded):
    return Scope(**json.loads(encoded))


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _command(name, params, scope, lease):
    if name not in _CATALOG or not isinstance(params, dict) or set(params) != set(_CATALOG[name][2]):
        raise ToolBlocked("unknown tool or unexpected arguments; see tool_help")
    if name.startswith("cua."):
        if scope.display is None:
            raise ToolBlocked("Cua requires a desktop lease")
        if name == "cua.status":
            return ["status"], ""
        if name == "cua.permissions":
            return ["permissions", "status"], ""
        if name == "cua.windows":
            body = {"app": _text(params["app"], "application", 120), "session": lease}
            return ["call", "list_windows"], _json(body)
        if scope.pid is None:
            raise ToolBlocked("pin the window from cua.windows before capture or input")
        body = {"pid": scope.pid, "window_id": scope.window_id, "session": lease}
        if name in ("cua.window", "cua.screenshot"):
            return ["call", "get_window_state"], _json(dict(body, tree_format="elements", max_elements=500))
        if any(type(params[k]) is not int or not 0 <= params[k] <= 100000 for k in ("x", "y")):
            raise ToolBlocked("invalid screenshot coordinates")
        return ["call", "click"], _json(dict(body, x=params["x"], y=params["y"], delivery_mode="background"))
    if scope.display is not None or scope.space is None:
        raise ToolBlocked("Ego requires an explicitly named Space and Profile")
    config = _json({"profile": scope.profile, "space": scope.space, "page": scope.page})
    script = f"const c = {config};\nconst rows = (await listTaskSpaces()).filter(s => s.name === c.space);\n"
    if name == "ego.create_space":
        if scope.page is not None:
            raise ToolBlocked("creating a Space requires a Space-wide lease")
        return ["nodejs"], script + (
            "if (rows.length) throw Error('Space exists; observe rather than recreate');\n"
            "const t = await createTaskSpace(c.space, {profileId:c.profile});\n"
            "console.log(JSON.stringify({spaceId:t.spaceId}));\n")
    if scope.page is None:
        raise ToolBlocked("Ego page actions require a Page lease")
    script += ("if (rows.length !== 1 || rows[0].ownership !== 'agent' || rows[0].profileId !== c.profile) "
               "throw Error('Space, Profile or owner is not verified');\n"
               "const t = await useTaskSpace(rows[0].id); const p = t.page(c.page);\n")
    if name == "ego.snapshot":
        return ["nodejs"], script + "console.log(await p.snapshot());\n"
    if name == "ego.screenshot":
        return ["nodejs"], script + "await p.screenshot({path:outputFile});\n"
    if name == "ego.click":
        ref = _text(params["ref"], "element ref", 20)
        if not re.fullmatch(r"@[1-9][0-9]{0,9}", ref):
            raise ToolBlocked("invalid Ego element ref")
        return ["nodejs"], script + f"await p.click({_json(ref)});\n"
    url = _text(params["url"], "URL", 4096)
    parts = urlsplit(url)
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None or "\\" in url:
        raise ToolBlocked("expected HTTP(S) URL without embedded credentials")
    return ["nodejs"], script + f"await p.goto({_json(url)});\n"


class ToolBridge:
    """The caller owns task authorization; a lease coordinates, but never grants, authority.

    Use a file-backed DB for cross-process fencing. Mutations require fresh target evidence
    before another write. Actions in flight at crash remain ambiguous, never auto-replayed.
    """

    def __init__(self, db_path, *, binaries=None, host="local", timeout=15, artifacts_root=None):
        self.host = _text(host, "local host id")
        self.timeout = max(0.1, min(120, float(timeout)))
        self.binaries = {}
        for kind, pinned in (binaries or {}).items():
            path = Path(pinned)
            if kind not in BINARIES or not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
                raise ToolBlocked("explicitly pin an existing local executable")
            self.binaries[kind] = str(path.resolve(strict=True))
        self.artifacts = Path(artifacts_root).resolve(strict=True) if artifacts_root else None
        if self.artifacts is not None and not self.artifacts.is_dir():
            raise ToolBlocked("artifact directory is unavailable")
        if str(db_path) != ":memory:":
            descriptor = os.open(db_path, os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.close(descriptor)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(db_path, isolation_level=None, timeout=5, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def close(self):
        self._db.close()

    def status(self):
        return [{"driver": key, "binary": binary, "installed": bool(self.binaries.get(key) or shutil.which(binary)),
                 "enabled": key in self.binaries, "permissions": "unknown", "account_identity": "not_checked"}
                for key, binary in BINARIES.items()]

    @contextmanager
    def _tx(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def acquire(self, owner, scope):
        _text(owner, "task or attempt id")
        if scope.host != self.host:
            raise ToolBlocked("not the configured local host")
        key = uuid.uuid4().hex
        with self._tx() as db:
            for row in db.execute("SELECT scope FROM fh_tool_hold UNION ALL "
                                  "SELECT scope FROM fh_tool_lease WHERE state='active'"):
                if scope.conflicts(_scope(row[0])):
                    raise ToolBlocked("resource busy or under manual control")
            db.execute("INSERT INTO fh_tool_lease(id,owner,scope,state) VALUES(?,?,?,'active')",
                       (key, owner, _json(asdict(scope))))
        return key

    def takeover(self, scope):
        """Fence all subsequent input, including copies of the old lease in other processes."""
        with self._tx() as db:
            db.execute("INSERT OR IGNORE INTO fh_tool_hold VALUES(?)", (_json(asdict(scope)),))
            for row in db.execute("SELECT id,scope FROM fh_tool_lease WHERE state='active'").fetchall():
                if scope.conflicts(_scope(row["scope"])):
                    db.execute("UPDATE fh_tool_lease SET state='revoked',observation=NULL WHERE id=?", (row["id"],))

    def resume(self, scope, *, observation):
        """Operator verified the target again; this enables reacquisition, never an old token."""
        _text(observation, "new target evidence reference", 512)
        with self._tx() as db:
            if not db.execute("DELETE FROM fh_tool_hold WHERE scope=?", (_json(asdict(scope)),)).rowcount:
                raise ToolBlocked("no matching takeover to release")

    def release(self, lease_id):
        with self._tx() as db:
            db.execute("UPDATE fh_tool_lease SET state='released',observation=NULL WHERE id=? AND state='active'",
                       (lease_id,))

    def _active(self, db, lease_id):
        row = db.execute("SELECT * FROM fh_tool_lease WHERE id=? AND state='active'", (lease_id,)).fetchone()
        if not row:
            raise ToolBlocked("invalid or revoked lease; re-observe before resuming")
        return row

    def dispatch(self, lease_id, action_id, name, params=None):
        """Send exactly one curated command; the rc alone does not verify a changed target."""
        params = {} if params is None else params
        _text(action_id, "action id")
        mutates = tool_help(name)["mutating"]
        kind = name.split(".")[0]
        if kind not in self.binaries:
            raise ToolBlocked("driver not explicitly enabled on this host")
        if name.endswith(".screenshot") and self.artifacts is None:
            raise ToolBlocked("configure a private artifact directory for image evidence")
        with self._tx() as db:
            row = self._active(db, lease_id)
            scope = _scope(row["scope"])
            argv, data = _command(name, params, scope, lease_id)
            digest = hashlib.sha256(_json([lease_id, name, params]).encode()).hexdigest()
            existing = db.execute("SELECT digest,state FROM fh_tool_action WHERE id=?", (action_id,)).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise ToolBlocked("action id reused with different lease, operation or arguments")
                result = {"id": action_id, "state": existing["state"], "replay": True}
                artifact = db.execute("SELECT path,bytes FROM fh_tool_artifact WHERE action=?", (action_id,)).fetchone()
                if artifact:
                    result["artifact"] = dict(artifact)
                image = db.execute("SELECT path,bytes FROM fh_tool_image WHERE action=?", (action_id,)).fetchone()
                if image:
                    result["image"] = dict(image, type="image/png")
                return result
            if db.execute("SELECT 1 FROM fh_tool_action WHERE lease=? AND state='dispatching'", (lease_id,)).fetchone():
                raise ToolBlocked("a command is running or unresolved; fence and observe before proceeding")
            if name.endswith(".click"):
                if not row["observation"] or row["observation"] != params["observation"]:
                    raise ToolBlocked("use this lease's latest snapshot before clicking")
                if not 0 <= time.time() - row["observed_at"] <= 60:
                    raise ToolBlocked("capture is stale; inspect target again")
            if mutates:
                pending = db.execute("""
                    SELECT l.scope,a.name FROM fh_tool_action a JOIN fh_tool_lease l ON l.id=a.lease
                    WHERE a.state IN ('dispatching','sent_unverified','unknown')""")
                if any(_CATALOG[r["name"]][0] and scope.conflicts(_scope(r["scope"])) for r in pending):
                    raise ToolBlocked("prior action has uncertain effects; observe and reconcile")
                db.execute("UPDATE fh_tool_lease SET observation=NULL WHERE id=?", (lease_id,))
            db.execute("INSERT INTO fh_tool_action(id,lease,name,digest,state,at) VALUES(?,?,?,?,'dispatching',?)",
                       (action_id, lease_id, name, digest, time.time()))
        result = self._run(lease_id, name, argv, data, action_id)
        result["state"] = ("sent_unverified" if result["ok"] else "unknown") if mutates else (
            "observed" if result["ok"] else "failed")
        with self._tx() as db:
            if "image" in result:
                image = result["image"]
                db.execute("INSERT INTO fh_tool_image VALUES(?,?,?)", (action_id, image["path"], image["bytes"]))
            if "artifact" in result:
                artifact = result["artifact"]
                db.execute("INSERT INTO fh_tool_artifact VALUES(?,?,?)",
                           (action_id, artifact["path"], artifact["bytes"]))
            updated = db.execute("UPDATE fh_tool_action SET state=? WHERE id=? AND state='dispatching'",
                                 (result["state"], action_id)).rowcount
            if not updated:
                result["state"] = db.execute("SELECT state FROM fh_tool_action WHERE id=?", (action_id,)).fetchone()[0]
            if result["ok"] and result.get("bytes") and name in ("cua.window", "ego.snapshot"):
                db.execute("UPDATE fh_tool_lease SET observation=?,observed_at=? WHERE id=? AND state='active'",
                           (action_id, time.time(), lease_id))
        return dict(id=action_id, replay=False, **result)

    def _run(self, lease_id, name, argv, data, action_id):
        # Captures are not task history: only keep raw output if an operator selected an artifact directory.
        env = {k: os.environ[k] for k in ("HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "SystemRoot") if k in os.environ}
        env["PATH"] = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        kind = name.split(".")[0]
        directory = Path(tempfile.mkdtemp(prefix=f"{lease_id}-", dir=self.artifacts)) if self.artifacts else None
        image = directory / "capture.png" if directory and name.endswith(".screenshot") else None
        if image:
            if kind == "cua":
                argv = [*argv, "--screenshot-out-file", str(image)]
            else:
                data = f"const outputFile = {_json(str(image))};\n" + data
        with tempfile.TemporaryFile() as output:
            command = [self.binaries[kind], *argv]
            with self._tx() as db:
                try:
                    self._active(db, lease_id)
                    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL,
                                            env=env, cwd=Path(self.binaries[kind]).parent)
                except (ToolBlocked, OSError):
                    return {"ok": False, "reason": "not_dispatched", "truncated": False}
            end = time.monotonic() + self.timeout
            cause = None
            try:
                first = True
                while True:
                    try:
                        proc.communicate(input=data.encode() if first else None, timeout=0.08)
                        break
                    except subprocess.TimeoutExpired:
                        first = False
                    with self._lock:
                        row = self._db.execute("SELECT state FROM fh_tool_lease WHERE id=?", (lease_id,)).fetchone()
                    if not row or row[0] != "active":
                        cause = "takeover_or_release"
                    elif os.fstat(output.fileno()).st_size > 32 * 1024 * 1024:
                        cause = "output_budget"
                    elif time.monotonic() >= end:
                        cause = "timeout"
                    if cause:
                        break
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            size = output.tell()
            output.seek(0)
            snippet = output.read(64 * 1024).decode("utf-8", errors="replace")
            result = {"ok": proc.returncode == 0 and not cause, "exit_code": proc.returncode,
                      "reason": cause or ("driver_error" if proc.returncode else None), "output": snippet,
                      "bytes": size, "truncated": size > 64 * 1024}
            if image is not None and result["ok"]:
                if image.is_symlink() or not image.is_file():
                    result.update(ok=False, reason="missing_image")
                else:
                    with image.open("rb") as handle:
                        png = handle.read(8) == b"\x89PNG\r\n\x1a\n"
                    if not png:
                        result.update(ok=False, reason="invalid_image")
                    else:
                        result["image"] = {"path": str(image), "type": "image/png", "bytes": image.stat().st_size}
            if directory is not None:
                destination = directory / "output"
                output.seek(0)
                with destination.open("xb") as handle:
                    shutil.copyfileobj(output, handle)
                result["artifact"] = {"path": str(destination), "action_id": action_id, "lease": lease_id,
                                      "type": "application/octet-stream", "bytes": size}
            return result

    def inspect(self, owner):
        """A bounded recovery list: no raw arguments, credentials or window contents."""
        _text(owner, "task or attempt id")
        with self._tx() as db:
            rows = db.execute("""SELECT l.id AS lease,l.scope,l.state AS lease_state,a.id AS action,a.name,
                              a.state,a.at,a.evidence,f.path AS artifact
                              FROM fh_tool_lease l LEFT JOIN fh_tool_action a ON a.lease=l.id
                              LEFT JOIN fh_tool_artifact f ON f.action=a.id WHERE l.owner=?
                              ORDER BY a.at DESC LIMIT 100""", (owner,))
            return [dict(dict(row), scope=json.loads(row["scope"])) for row in rows]

    def reconcile(self, action_id, outcome, evidence):
        """Record observed target state; never automatically retry even if not applied."""
        _text(evidence, "evidence reference", 512)
        if outcome not in ("applied", "not_applied"):
            raise ToolBlocked("record applied or not_applied after checking the target")
        with self._tx() as db:
            row = db.execute("SELECT a.name,a.state,l.state AS lease_state FROM fh_tool_action a "
                             "JOIN fh_tool_lease l ON l.id=a.lease WHERE a.id=?", (action_id,)).fetchone()
            if not row or not _CATALOG[row["name"]][0] or row["state"] not in _UNRESOLVED:
                raise ToolBlocked("no uncertain mutation to reconcile")
            if row["state"] == "dispatching" and row["lease_state"] == "active":
                raise ToolBlocked("fence the running attempt before reconciling its state")
            db.execute("UPDATE fh_tool_action SET state=?,evidence=? WHERE id=?", (outcome, evidence, action_id))


def main(argv=None):
    """Local operator entry point. Exposes neither a remotely callable shell nor an installer."""
    parser = argparse.ArgumentParser(prog="python -m freehand.hybrid.tools_bridge")
    parser.add_argument("--db", help="explicit local workbench DB path; omitted for catalog/help")
    parser.add_argument("--cua", help="absolute path to trusted, installed cua-driver (dispatch only)")
    parser.add_argument("--ego", help="absolute path to trusted, installed ego-browser (dispatch only)")
    parser.add_argument("--artifacts", help="existing private output directory (optional)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("catalog").add_argument("query", nargs="?", default="")
    commands.add_parser("help").add_argument("name")
    commands.add_parser("status")
    commands.add_parser("inspect").add_argument("owner")
    acquire = commands.add_parser("acquire")
    acquire.add_argument("owner", help="task or attempt identifier")
    acquire.add_argument("scope", help="scope object as JSON, for example a local host/display or Profile/Space/Page")
    commands.add_parser("release").add_argument("lease")
    commands.add_parser("takeover").add_argument("scope")
    resume = commands.add_parser("resume")
    resume.add_argument("scope")
    resume.add_argument("observation", help="operator's fresh target evidence reference")
    run = commands.add_parser("dispatch")
    run.add_argument("lease")
    run.add_argument("action_id")
    run.add_argument("name", choices=tuple(_CATALOG))
    run.add_argument("params", nargs="?", default="{}", help="JSON object; never executable code")
    verify = commands.add_parser("reconcile")
    verify.add_argument("action_id")
    verify.add_argument("outcome", choices=("applied", "not_applied"))
    verify.add_argument("evidence", help="verified target-state evidence reference")
    args = parser.parse_args(argv)
    if args.command == "catalog":
        result = tool_catalog(args.query)
    elif args.command == "help":
        try:
            result = tool_help(args.name)
        except ToolBlocked as err:
            parser.error(str(err))
    else:
        if not args.db:
            parser.error("--db is required for this command")
        bridge = None
        try:
            bridge = ToolBridge(args.db, binaries={k: getattr(args, k) for k in BINARIES if getattr(args, k)},
                                artifacts_root=args.artifacts)
            scope = Scope(**json.loads(args.scope)) if hasattr(args, "scope") else None
            if args.command == "acquire":
                result = {"lease": bridge.acquire(args.owner, scope)}
            elif args.command == "takeover":
                bridge.takeover(scope)
                result = {"state": "user_control"}
            elif args.command == "resume":
                bridge.resume(scope, observation=args.observation)
                result = {"state": "ready_for_new_lease"}
            elif args.command == "release":
                bridge.release(args.lease)
                result = {"state": "released"}
            elif args.command == "dispatch":
                result = bridge.dispatch(args.lease, args.action_id, args.name, json.loads(args.params))
            elif args.command == "reconcile":
                bridge.reconcile(args.action_id, args.outcome, args.evidence)
                result = {"state": args.outcome}
            elif args.command == "inspect":
                result = bridge.inspect(args.owner)
            else:
                result = bridge.status()
        except (OSError, ValueError, TypeError, sqlite3.Error) as err:
            parser.error(str(err))
        finally:
            if bridge is not None:
                bridge.close()
    # A nonzero driver exit reports a machine-readable outcome as well as an error exit.
    print(json.dumps(result, ensure_ascii=True))
    return 1 if isinstance(result, dict) and result.get("state") in {"unknown", "failed", "dispatching"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
