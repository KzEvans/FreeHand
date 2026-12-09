"""Opt-in local Cua/Ego commands and durable fencing for a single-host workbench.

Discovery never launches a program. Paths to trusted, already installed binaries are supplied
by the desktop operator, not by a task or a web request. No installer, arbitrary script, MCP
method, OS permission grant, profile/account switch or driver daemon management is exposed.
The optional Edge check records only a targeted footprint and a local operator's verification;
it never opens a page or installs an extension.
Only a separate workbench fixture recipe may issue a verified, once-only loopback button action.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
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
EDGE_ADDONS_HOST = "microsoftedge.microsoft.com"
_EDGE_ID = re.compile(r"[a-p]{32}")
_EDGE_REF = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}")
_EDGE_PROFILE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
LOOPBACK_FIXTURE_TITLE = "Freehand Hybrid Local Tool Fixture"
_SCOPED_BUTTON = "ego.loopback_button"
_FIXTURE_RECEIPT = "FREEHAND_FIXTURE_V1 "
_FIXTURE_ORIGIN = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})")
_FIXTURE_NAME = re.compile(r"[\w .-]{1,80}")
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
    _SCOPED_BUTTON: (True, "Run one verified button action in the explicitly approved local fixture.", ()),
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
CREATE TABLE IF NOT EXISTS fh_tool_edge_handoff(
  id TEXT PRIMARY KEY, host TEXT NOT NULL, task TEXT NOT NULL, attempt TEXT NOT NULL,
  digest TEXT NOT NULL, review TEXT NOT NULL, before_proof TEXT NOT NULL,
  after_proof TEXT, state TEXT NOT NULL, at REAL NOT NULL, UNIQUE(host,task,attempt));
CREATE UNIQUE INDEX IF NOT EXISTS fh_tool_edge_pending
  ON fh_tool_edge_handoff(host) WHERE state='manual_unverified';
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


@dataclass(frozen=True)
class LoopbackButtonAction:
    """A sealed recipe for a self-contained, operator-controlled fixture, not arbitrary local sites.

    The fixture is already open at the origin's root, with no frames, network hooks, prompts or external links.
    Its one accessible status changes between the specified names without replacing the button or document.
    The workbench cannot sandbox the app's own code; the caller must trust and approve the fixture.
    """

    origin: str
    button_name: str
    before_status: str
    after_status: str

    def __post_init__(self):
        match = _FIXTURE_ORIGIN.fullmatch(self.origin) if isinstance(self.origin, str) else None
        if not match or not 1024 <= int(match[1]) <= 65535:
            raise ToolBlocked("fixture requires an exact http://127.0.0.1:PORT origin with a high port")
        for value in (self.button_name, self.before_status, self.after_status):
            if not isinstance(value, str) or value != value.strip() or not _FIXTURE_NAME.fullmatch(value):
                raise ToolBlocked("fixture requires exact, plain accessible names; selectors are not accepted")
        if self.before_status == self.after_status:
            raise ToolBlocked("fixture verification needs a distinct before and after status")


# Ego's public v2 contract: task.tabs() identifies the tab, snapshot subtree roots resolve a unique locator,
# and refs are tied to the target document. Unknown snapshot formats must not trigger another action path.
_FIXTURE_PROGRAM = r"""
const url = c.origin + "/";
const rows = (await listTaskSpaces()).filter(s => s.name === c.space);
if (rows.length !== 1 || rows[0].ownership !== "agent" || rows[0].profileId !== c.profile ||
    !Number.isSafeInteger(rows[0].id) || rows[0].id <= 0 ||
    (c.pin && c.pin.space !== rows[0].id)) throw Error("Fixture Space not verified");
const t = await useTaskSpace(rows[0].id);

async function current(expected) {
    const tabs = await t.tabs();
    const tab = tabs[0];
    if (tabs.length !== 1 || tab.label !== c.page || tab.openedBy !== "agent" ||
        tab.url !== url || tab.title !== c.title || !/^[A-Za-z0-9_-]{1,120}$/.test(tab.targetId) ||
        (expected !== null && expected !== tab.targetId)) throw Error("Fixture tab not verified");
    const info = await tab.page.info();
    if (!info || info.dialog || info.url !== url || info.title !== c.title) throw Error("Fixture not ready");
    return tab;
}

async function subtree(p, root, role, name) {
    const snapshot = await p.snapshot({scope: "subtree", root, includeActionMarks: true, includeStableLocator: false});
    const line = snapshot.split(/\r?\n/).slice(1).find(entry => entry.trim());
    const node = /^\s*(?:- )?([a-z]+) "([^"]+)"(?: \[ref=([1-9][0-9]{0,9})\])?\s*$/.exec(line || "");
    if (!node || node[1] !== role || node[2] !== name) throw Error("Fixture element not verified");
    return node[3] ? "@" + node[3] : null;
}

const tab = await current(c.pin ? c.pin.target : null);
const page = tab.page;
const status = c.phase === "verify" ? c.after_status : c.before_status;
await subtree(page, "loc=role:status", "status", status);
let ref;
if (c.phase === "before") {
    ref = await subtree(page, 'loc=role:button[name="' + c.button_name + '"]', "button", c.button_name);
    if (!ref) throw Error("Fixture button needs a document-bound reference");
} else {
    ref = c.pin.ref;
    if (!/^@[1-9][0-9]{0,9}$/.test(ref) ||
        (await subtree(page, ref, "button", c.button_name)) !== ref) throw Error("Fixture reference is stale");
}
await current(tab.targetId);
if (c.phase === "click") await page.click(ref, {clickCount: 1, timeout: 2500});
console.log(c.receipt + JSON.stringify({nonce: c.nonce, phase: c.phase, space: rows[0].id, target: tab.targetId, ref}));
"""


def _fixture_program(scope, recipe, phase, nonce, pin):
    config = dict(asdict(recipe), profile=scope.profile, space=scope.space, page=scope.page,
                  title=LOOPBACK_FIXTURE_TITLE, phase=phase, nonce=nonce, pin=pin, receipt=_FIXTURE_RECEIPT)
    return f"const c = {_json(config)};\n" + _FIXTURE_PROGRAM


def _fixture_pin(result, nonce, phase):
    if not result.get("ok") or result.get("truncated"):
        return None
    rows = [line[len(_FIXTURE_RECEIPT):] for line in result.get("output", "").splitlines()
            if line.startswith(_FIXTURE_RECEIPT)]
    if len(rows) != 1 or len(rows[0]) > 512:
        return None
    try:
        proof = json.loads(rows[0])
    except ValueError:
        return None
    if (not isinstance(proof, dict) or set(proof) != {"nonce", "phase", "space", "target", "ref"}
            or proof["nonce"] != nonce or proof["phase"] != phase or not _positive(proof["space"])
            or not isinstance(proof["target"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", proof["target"])
            or not isinstance(proof["ref"], str) or not re.fullmatch(r"@[1-9][0-9]{0,9}", proof["ref"])):
        return None
    return {k: proof[k] for k in ("space", "target", "ref")}


def edge_store_url(url, extension_id):
    """Normalize an official Edge Add-ons listing for exactly this extension ID, without network I/O."""
    if not isinstance(extension_id, str) or not _EDGE_ID.fullmatch(extension_id):
        raise ToolBlocked("expected a 32-character Edge extension ID (a–p)")
    if (not isinstance(url, str) or len(url) > 2048 or "\\" in url
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)):
        raise ToolBlocked("invalid Edge Add-ons URL")
    try:
        parts = urlsplit(url)
    except ValueError as err:
        raise ToolBlocked("invalid Edge Add-ons URL") from err
    path = rf"/addons/detail/(?:[a-zA-Z0-9_-]{{1,160}}/)?{extension_id}/?"
    if parts.scheme != "https" or parts.netloc.lower() != EDGE_ADDONS_HOST or not re.fullmatch(path, parts.path):
        raise ToolBlocked("use the official HTTPS Edge Add-ons detail page for the exact extension ID")
    # Discard aliases, queries and fragments, not only tracking values that are known today.
    return f"https://{EDGE_ADDONS_HOST}/addons/detail/{extension_id}/"


def _edge_ref(value, field):
    if not isinstance(value, str) or not _EDGE_REF.fullmatch(value):
        raise ToolBlocked(f"invalid {field}; use a short reference, not raw content")
    return value


def _edge_directory(path, *, parent=None):
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise ToolBlocked("safe local Edge profile inspection is unavailable on this system")
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


@dataclass(frozen=True)
class _EdgeProfile:
    path: Path
    file_id: tuple[int, int]

    @property
    def fingerprint(self):
        return hashlib.sha256(_json([str(self.path), self.file_id]).encode()).hexdigest()

    @classmethod
    def pin(cls, directory):
        path = Path(directory)
        if not path.is_absolute():
            raise ToolBlocked("configure an absolute dedicated Edge Profile directory")
        try:
            path = path.resolve(strict=True)
            if path in {Path(path.anchor), Path.home().resolve()}:
                raise ToolBlocked("configure a dedicated Edge Profile, not a root or home directory")
            fd = _edge_directory(path)
            try:
                stat = os.fstat(fd)
                return cls(path, (stat.st_dev, stat.st_ino))
            finally:
                os.close(fd)
        except (OSError, RuntimeError) as err:
            raise ToolBlocked("configured Edge Profile is unavailable") from err

    def footprint(self, extension_id):
        """Stat only Extensions/<expected ID>; no enumeration, manifests, settings or cookies."""
        try:
            profile = _edge_directory(self.path)
        except OSError as err:
            raise ToolBlocked("configured Edge Profile changed or is unavailable") from err
        try:
            stat = os.fstat(profile)
            if self.file_id != (stat.st_dev, stat.st_ino):
                raise ToolBlocked("configured Edge Profile identity changed; check it before proceeding")
            try:
                extensions = _edge_directory("Extensions", parent=profile)
                try:
                    os.close(_edge_directory(extension_id, parent=extensions))
                    return "present"
                finally:
                    os.close(extensions)
            except FileNotFoundError:
                return "not_observed"
            except OSError:
                return "unknown"
        finally:
            os.close(profile)


def _edge_digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _fresh_edge_proof(proof, not_before=None):
    age = time.time() - proof["observed_at"]
    if not -5 <= age <= 120 or (not_before is not None and proof["observed_at"] < not_before):
        raise ToolBlocked("record a fresh observation in the dedicated Edge Profile")


def _edge_outcome(proof):
    if proof["observed_state"] == "enabled":
        return "accepted" if proof["feature_check"] == "passed" else "installed_feature_unverified"
    if proof["observed_state"] == "disabled":
        return "installed_disabled"
    return "not_installed"


class ToolBridge:
    """The caller owns task authorization; a lease coordinates, but never grants, authority.

    Use a file-backed DB for cross-process fencing. Mutations require fresh target evidence
    before another write. Actions in flight at crash remain ambiguous, never auto-replayed.
    """

    def __init__(self, db_path, *, binaries=None, host="local", timeout=15, artifacts_root=None, edge_profiles=None):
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
        self.edge_profiles = {}
        for alias, directory in (edge_profiles or {}).items():
            if not isinstance(alias, str) or not _EDGE_PROFILE.fullmatch(alias):
                raise ToolBlocked("invalid dedicated Edge Profile alias")
            profile = _EdgeProfile.pin(directory)
            if any(profile.file_id == p.file_id for p in self.edge_profiles.values()):
                raise ToolBlocked("do not register the same Edge Profile under multiple aliases")
            self.edge_profiles[alias] = profile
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
            if db.execute("SELECT 1 FROM fh_tool_edge_handoff WHERE host=? AND state='manual_unverified'",
                          (self.host,)).fetchone():
                raise ToolBlocked("browser/desktop under manual control for a pending Edge handoff")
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

    def release_stopped_observer(self, owner):
        """Called after independent operator confirmation that this read-only worker stopped."""
        _text(owner, "stopped workflow attempt")
        with self._tx() as db:
            leases = db.execute("SELECT id FROM fh_tool_lease WHERE owner=? AND state='active'", (owner,)).fetchall()
            count = 0
            for row in leases:
                lease = row["id"]
                names = db.execute("SELECT name FROM fh_tool_action WHERE lease=?", (lease,)).fetchall()
                if any(name["name"] not in _CATALOG or _CATALOG[name["name"]][0] for name in names):
                    raise ToolBlocked("Mutation requires separate reconciliation.")
                db.execute("UPDATE fh_tool_action SET state='unknown' WHERE lease=? AND state='dispatching'", (lease,))
                db.execute("UPDATE fh_tool_lease SET state='released',observation=NULL WHERE id=?", (lease,))
                count += 1
            return count

    def _active(self, db, lease_id):
        row = db.execute("SELECT * FROM fh_tool_lease WHERE id=? AND state='active'", (lease_id,)).fetchone()
        if not row:
            raise ToolBlocked("invalid or revoked lease; re-observe before resuming")
        return row

    def run_loopback_button(self, lease_id, action_id, recipe):
        """After approval in the calling workbench, run at most one click and independently verify it."""
        _text(action_id, "action id")
        if type(recipe) is not LoopbackButtonAction or "ego" not in self.binaries:
            raise ToolBlocked("a trusted fixture recipe and explicitly enabled local Ego driver are required")
        with self._tx() as db:
            row = self._active(db, lease_id)
            scope = _scope(row["scope"])
            if not (scope.profile and scope.space and scope.page):
                raise ToolBlocked("fixture requires a pinned Profile, agent Space and Page")
            digest = hashlib.sha256(_json([row["owner"], asdict(scope), _SCOPED_BUTTON, asdict(recipe)]).encode())
            seal = digest.hexdigest()
            existing = db.execute("SELECT digest,state FROM fh_tool_action WHERE id=?", (action_id,)).fetchone()
            if existing:
                if existing["digest"] != seal:
                    raise ToolBlocked("action id reused with a different fixture, scope or attempt")
                state = existing["state"]
                return {"id": action_id, "state": state, "ok": state == "applied", "replay": True}
            self._guard_mutation(db, scope)
            if db.execute("SELECT 1 FROM fh_tool_action WHERE lease=? AND state='dispatching'", (lease_id,)).fetchone():
                raise ToolBlocked("a command is already running for this lease")
            db.execute("UPDATE fh_tool_lease SET observation=NULL WHERE id=?", (lease_id,))
            db.execute("INSERT INTO fh_tool_action(id,lease,name,digest,state,at) VALUES(?,?,?,?,'dispatching',?)",
                       (action_id, lease_id, _SCOPED_BUTTON, seal, time.time()))

        phase, state, reason = "before", "blocked", "fixture_precondition_unverified"
        proof = None
        try:
            proof = self._fixture_round(lease_id, action_id, scope, recipe, phase)
            if proof:
                phase, state, reason = "click", "unknown", "fixture_click_unverified"
                sent = self._fixture_round(lease_id, action_id, scope, recipe, phase, proof)
                if sent == proof:
                    phase, reason = "verify", "fixture_postcondition_unverified"
                    after = self._fixture_round(lease_id, action_id, scope, recipe, phase, proof)
                    if after == proof:
                        state, reason = "applied", None
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            # The readonly first round cannot click. Once the click round starts, never assume it did not land.
            state = "blocked" if phase == "before" else "unknown"
        evidence = None
        with self._tx() as db:
            current = db.execute("SELECT state FROM fh_tool_lease WHERE id=?", (lease_id,)).fetchone()
            if state == "applied" and (not current or current[0] != "active"):
                state, reason = "unknown", "fixture_lease_fenced_before_confirmation"
            if state == "applied":
                evidence = {"source": "ego_fixture", "before": recipe.before_status, "after": recipe.after_status}
            updated = db.execute("UPDATE fh_tool_action SET state=?,evidence=? WHERE id=? AND state='dispatching'",
                                 (state, _json(evidence) if evidence else None, action_id)).rowcount
            if not updated:
                state = db.execute("SELECT state FROM fh_tool_action WHERE id=?", (action_id,)).fetchone()[0]
                evidence = None
        return {"id": action_id, "state": state, "ok": state == "applied", "reason": reason, "replay": False,
                **({"evidence": evidence} if evidence else {})}

    def _fixture_round(self, lease_id, action_id, scope, recipe, phase, pin=None):
        nonce = uuid.uuid4().hex
        code = _fixture_program(scope, recipe, phase, nonce, pin)
        result = self._run(lease_id, _SCOPED_BUTTON, ["nodejs"], code, action_id, persist_output=False)
        return _fixture_pin(result, nonce, phase)

    @staticmethod
    def _guard_mutation(db, scope):
        pending = db.execute("""
            SELECT l.scope,a.name FROM fh_tool_action a JOIN fh_tool_lease l ON l.id=a.lease
            WHERE a.state IN ('dispatching','sent_unverified','unknown')""")
        if any(_CATALOG[r["name"]][0] and scope.conflicts(_scope(r["scope"])) for r in pending):
            raise ToolBlocked("prior action has uncertain effects; observe and reconcile")

    def dispatch(self, lease_id, action_id, name, params=None):
        """Send exactly one curated command; the rc alone does not verify a changed target."""
        params = {} if params is None else params
        _text(action_id, "action id")
        if name == _SCOPED_BUTTON:
            raise ToolBlocked("fixture actions require the separately approved workbench recipe path")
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
                self._guard_mutation(db, scope)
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

    def _run(self, lease_id, name, argv, data, action_id, *, persist_output=True):
        # Captures are not task history: only keep raw output if an operator selected an artifact directory.
        env = {k: os.environ[k] for k in ("HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "SystemRoot") if k in os.environ}
        env["PATH"] = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        kind = name.split(".")[0]
        directory = (Path(tempfile.mkdtemp(prefix=f"{lease_id}-", dir=self.artifacts))
                     if self.artifacts and persist_output else None)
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

    def _edge_profile(self, alias):
        if not isinstance(alias, str) or alias not in self.edge_profiles:
            raise ToolBlocked("pin a dedicated Edge Profile in trusted local configuration")
        return self.edge_profiles[alias]

    def edge_status(self, profile, extension_id):
        """Passive footprint; only Edge itself and a functional check can establish acceptance."""
        if not isinstance(extension_id, str) or not _EDGE_ID.fullmatch(extension_id):
            raise ToolBlocked("invalid Edge extension ID")
        pinned = self._edge_profile(profile)
        return {"profile": profile, "extension_id": extension_id, "file_footprint": pinned.footprint(extension_id),
                "status": "needs_browser_observation", "details_url": f"edge://extensions/?id={extension_id}"}

    def edge_review(self, task_id, attempt_id, profile, extension_id, store_url):
        """Show exactly the local target and store listing the operator can approve."""
        task_id = _edge_ref(task_id, "task id")
        attempt_id = _edge_ref(attempt_id, "attempt id")
        store = edge_store_url(store_url, extension_id)
        review = dict(self.edge_status(profile, extension_id), host=self.host, task_id=task_id, attempt_id=attempt_id,
                      profile_fingerprint=self._edge_profile(profile).fingerprint, store_url=store)
        return dict(review, digest=_edge_digest(review))

    def _edge_proof(self, review, observed_profile, observed_extension_id, observed_state,
                    evidence, observed_at, feature_check):
        pinned = self._edge_profile(review["profile"])
        if (not isinstance(observed_profile, (str, Path)) or Path(observed_profile) != pinned.path
                or pinned.fingerprint != review["profile_fingerprint"]):
            raise ToolBlocked("observed Profile Path from edge://version does not match the reviewed dedicated Profile")
        if observed_extension_id != review["extension_id"]:
            raise ToolBlocked("the observed Edge extension ID does not match the reviewed target")
        if observed_state not in ("enabled", "disabled", "absent"):
            raise ToolBlocked("confirm enabled, disabled or absent in the target Edge Profile; unknown is not evidence")
        if (feature_check not in ("not_run", "failed", "passed")
                or (observed_state != "enabled" and feature_check != "not_run")):
            raise ToolBlocked("record the functional check separately for the enabled target extension")
        if type(observed_at) not in (int, float) or not 0 < observed_at < 1e11:
            raise ToolBlocked("invalid observation timestamp")
        return {"source": "local_operator", "observed_state": observed_state, "observed_at": observed_at,
                "evidence": _edge_ref(evidence, "evidence reference"), "feature_check": feature_check}

    @staticmethod
    def _edge_result(row, *, replay=False, include_manual=False):
        review = json.loads(row["review"])
        result = {"id": row["id"], "state": row["state"], "replay": replay,
                  "task_id": row["task"], "attempt_id": row["attempt"], "profile": review["profile"],
                  "extension_id": review["extension_id"], "details_url": review["details_url"],
                  "observation": json.loads(row["after_proof"] or row["before_proof"]), "automatic_dispatch": False}
        if include_manual and row["state"] == "manual_unverified":
            result["store_url"] = review["store_url"]
            result["next"] = "local_operator_only; verify the Profile, listing and prompts before acting"
        return result

    def edge_handoff(self, action_id, review, *, approval_digest=None, observed_profile, observed_extension_id,
                     observed_state, evidence, observed_at, feature_check="not_run"):
        """Record one approved, local-only handoff; never open the store or install an extension."""
        _edge_ref(action_id, "action id")
        if not isinstance(review, dict) or set(review) != {
            "task_id", "attempt_id", "host", "profile", "extension_id", "profile_fingerprint", "details_url",
            "store_url", "file_footprint", "status", "digest",
        }:
            raise ToolBlocked("use the reviewed task/attempt target")
        proof = self._edge_proof(review, observed_profile, observed_extension_id, observed_state,
                                evidence, observed_at, feature_check)
        if self.host != review["host"]:
            raise ToolBlocked("this Edge review is bound to a different host")
        if observed_state == "absent" and (
            not isinstance(approval_digest, str) or not isinstance(review["digest"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", approval_digest)
            or not hmac.compare_digest(approval_digest, review["digest"])
        ):
            raise ToolBlocked("separately approve this exact reviewed task, attempt, Profile, listing and target ID")
        digest = _edge_digest([review, approval_digest, proof])
        with self._tx() as db:
            existing = db.execute("SELECT * FROM fh_tool_edge_handoff WHERE id=?", (action_id,)).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise ToolBlocked("Edge action id reused with different target, approval or evidence")
                return self._edge_result(existing, replay=True)
            task, attempt = review["task_id"], review["attempt_id"]
            actual = self.edge_review(task, attempt, review["profile"], review["extension_id"], review["store_url"])
            if actual != review:
                raise ToolBlocked("review target or footprint changed; review and observe again")
            _fresh_edge_proof(proof)
            state = _edge_outcome(proof)
            if observed_state == "absent":
                if review["file_footprint"] != "not_observed":
                    raise ToolBlocked("local footprint is present or uncertain; do not reinstall without resolving it")
                pending_scopes = db.execute(
                    "SELECT scope FROM fh_tool_hold UNION ALL SELECT scope FROM fh_tool_lease WHERE state='active'")
                if any(_scope(row["scope"]).host == self.host for row in pending_scopes):
                    raise ToolBlocked("release ongoing local automation or manual control before Edge handoff")
                if db.execute("SELECT 1 FROM fh_tool_edge_handoff WHERE host=? AND state='manual_unverified'",
                              (self.host,)).fetchone():
                    raise ToolBlocked("an Edge handoff is already waiting for local verification")
                unresolved = db.execute("""
                    SELECT l.scope,a.name FROM fh_tool_action a JOIN fh_tool_lease l ON l.id=a.lease
                    WHERE a.state IN ('dispatching','sent_unverified','unknown')""")
                if any(_scope(row["scope"]).host == self.host and _CATALOG[row["name"]][0] for row in unresolved):
                    raise ToolBlocked("reconcile uncertain local actions before Edge handoff")
                state = "manual_unverified"
            try:
                db.execute("""
                    INSERT INTO fh_tool_edge_handoff(id,host,task,attempt,digest,review,before_proof,state,at)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                           (action_id, self.host, task, attempt, digest, _json(review),
                            _json(proof), state, time.time()))
            except sqlite3.IntegrityError as err:
                raise ToolBlocked("Edge result exists for this task attempt; recover it, do not replay") from err
            row = db.execute("SELECT * FROM fh_tool_edge_handoff WHERE id=?", (action_id,)).fetchone()
            return self._edge_result(row, include_manual=True)

    def edge_inspect(self, action_id):
        """Recover a local task-bound record without repeating or reissuing the handoff."""
        _edge_ref(action_id, "action id")
        with self._tx() as db:
            row = db.execute("SELECT * FROM fh_tool_edge_handoff WHERE id=? AND host=?",
                             (action_id, self.host)).fetchone()
            if not row:
                raise ToolBlocked("unknown local Edge action")
            return self._edge_result(row)

    def edge_accept(self, action_id, *, observed_profile, observed_extension_id, observed_state,
                    evidence, observed_at, feature_check="not_run"):
        """End manual handoff only after observing the same target again, not a click or driver exit."""
        _edge_ref(action_id, "action id")
        with self._tx() as db:
            row = db.execute("SELECT * FROM fh_tool_edge_handoff WHERE id=? AND host=?",
                             (action_id, self.host)).fetchone()
            if not row:
                raise ToolBlocked("unknown local Edge action")
            review = json.loads(row["review"])
            proof = self._edge_proof(review, observed_profile, observed_extension_id, observed_state,
                                    evidence, observed_at, feature_check)
            status = self.edge_status(review["profile"], review["extension_id"])
            if row["after_proof"] == _json(proof):
                return self._edge_result(row, replay=True)
            if row["state"] != "manual_unverified":
                raise ToolBlocked("this Edge handoff is already resolved; never repeat the action")
            _fresh_edge_proof(proof, not_before=row["at"])
            if proof["evidence"] == json.loads(row["before_proof"])["evidence"]:
                raise ToolBlocked("provide new, post-handoff evidence")
            if observed_state == "absent" and status["file_footprint"] != "not_observed":
                raise ToolBlocked("local footprint is present or uncertain; re-check the target")
            db.execute("UPDATE fh_tool_edge_handoff SET state=?,after_proof=? WHERE id=?",
                       (_edge_outcome(proof), _json(proof), action_id))
            row = db.execute("SELECT * FROM fh_tool_edge_handoff WHERE id=?", (action_id,)).fetchone()
            return self._edge_result(row)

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
    parser.add_argument("--edge-profile", action="append", default=[], metavar="ALIAS=/PROFILE/PATH",
                        help="an explicitly dedicated, existing Edge Profile (not discovered automatically)")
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
    edge_status = commands.add_parser("edge-status")
    edge_status.add_argument("profile")
    edge_status.add_argument("extension_id")
    edge_review = commands.add_parser("edge-review")
    for name in ("task_id", "attempt_id", "profile", "extension_id", "store_url"):
        edge_review.add_argument(name)
    commands.add_parser("edge-inspect").add_argument("action_id")
    for name in ("edge-handoff", "edge-accept"):
        command = commands.add_parser(name)
        command.add_argument("action_id")
        if name == "edge-handoff":
            command.add_argument("review", help="JSON returned by edge-review")
            command.add_argument("--approval-digest", help="approve this exact reviewed target (manual step only)")
        command.add_argument("--observed-profile", required=True, help="Profile Path shown on edge://version")
        command.add_argument("--observed-extension-id", required=True)
        command.add_argument("--observed-state", required=True, choices=("enabled", "disabled", "absent"))
        command.add_argument("--observed-at", required=True, type=float, help="observation time, Unix seconds")
        command.add_argument("--evidence", required=True, help="opaque local evidence reference (no raw content)")
        command.add_argument("--feature-check", choices=("not_run", "failed", "passed"), default="not_run")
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
            profiles = {}
            for value in args.edge_profile:
                alias, sep, directory = value.partition("=")
                if not sep or alias in profiles:
                    raise ToolBlocked("configure each dedicated Edge Profile using a unique ALIAS=/absolute/path")
                profiles[alias] = directory
            bridge = ToolBridge(args.db, binaries={k: getattr(args, k) for k in BINARIES if getattr(args, k)},
                                artifacts_root=args.artifacts, edge_profiles=profiles)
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
            elif args.command == "edge-status":
                result = bridge.edge_status(args.profile, args.extension_id)
            elif args.command == "edge-review":
                result = bridge.edge_review(args.task_id, args.attempt_id, args.profile,
                                            args.extension_id, args.store_url)
            elif args.command == "edge-inspect":
                result = bridge.edge_inspect(args.action_id)
            elif args.command in {"edge-handoff", "edge-accept"}:
                proof = {key: getattr(args, key) for key in (
                    "observed_profile", "observed_extension_id", "observed_state", "observed_at", "evidence",
                    "feature_check")}
                if args.command == "edge-handoff":
                    result = bridge.edge_handoff(args.action_id, json.loads(args.review),
                                                 approval_digest=args.approval_digest, **proof)
                else:
                    result = bridge.edge_accept(args.action_id, **proof)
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
