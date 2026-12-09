"""Bounded source handoffs for the opt-in workbench.

Only explicitly selected project sources are resolved. Verified byte snapshots, locally cached text
and text actually retained by a provider session are distinct. None can grant execution rights.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict
from pathlib import Path

from . import artifacts
from .local_project import artifact_receipt

MAX_ARTIFACTS = 4
MAX_DEPENDENCIES = 12
MAX_ARTIFACT_PAGE = 4096
DEFAULT_ARTIFACT_PAGE = 2048
DEPENDENCY_PAGE = 800
MAX_HANDOFF_TEXT = 16384
_ARTIFACT_ID = re.compile(r"[0-9a-f]{64}\Z")
_VERSION = re.compile(r"sha256:[0-9a-f]{64}\Z")
_READY = frozenset(("excerpt", "retained"))
_REF_FIELDS = ("kind", "project_id", "id", "version", "offset", "limit")


class SourceError(ValueError):
    """Invalid or stale source handoff, not permission to read a broader source."""


class ExcerptCache:
    """Process-local LRU of small vetted literal fragments, never a source of freshness or session state."""

    def __init__(self, limit=64):
        if type(limit) is not int or not 1 <= limit <= 128:
            raise SourceError("Invalid excerpt cache size.")
        self.limit = limit
        self._pages = OrderedDict()
        self._lock = threading.Lock()

    def _get(self, key):
        with self._lock:
            if key not in self._pages:
                return None
            self._pages.move_to_end(key)
            return dict(self._pages[key])

    def _put(self, key, page):
        with self._lock:
            self._pages[key] = dict(page)
            self._pages.move_to_end(key)
            while len(self._pages) > self.limit:
                self._pages.popitem(last=False)

    def _forget(self, key):
        with self._lock:
            self._pages.pop(key, None)


def _key(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 512 or "\x00" in value:
        raise SourceError(f"Invalid {name}.")
    return value


def _text_prefix(text, amount):
    return text.encode("utf-8")[:amount].decode("utf-8", errors="ignore")


def _sha(obj):
    return "sha256:" + hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _selection(value):
    if isinstance(value, str):
        value = {"id": value}
    if not isinstance(value, dict) or value.keys() - {"id", "version", "offset", "limit"}:
        raise SourceError("Select only an artifact ID, exact version and byte range.")
    aid = value.get("id")
    version = value.get("version")
    offset = value.get("offset", 0)
    limit = value.get("limit", DEFAULT_ARTIFACT_PAGE)
    if not isinstance(aid, str) or not _ARTIFACT_ID.fullmatch(aid):
        raise SourceError("Invalid artifact ID.")
    if version is not None and (not isinstance(version, str) or not _VERSION.fullmatch(version)):
        raise SourceError("Invalid selected artifact version.")
    if type(offset) is not int or not 0 <= offset <= artifacts.MAX_FILE_BYTES:
        raise SourceError("Invalid selected byte offset.")
    if type(limit) is not int or not artifacts.MIN_PAGE_BYTES <= limit <= MAX_ARTIFACT_PAGE:
        raise SourceError("Artifact fragment exceeds the page bounds.")
    return aid, version, offset, limit


def _ref(kind, project, source_id, version, offset, limit):
    return dict(zip(_REF_FIELDS, (kind, project, source_id, version, offset, limit)))


def _validate_ref(value, project):
    if not isinstance(value, dict) or set(value) != set(_REF_FIELDS) or value["project_id"] != project:
        raise SourceError("Source read is outside the selected project.")
    kind, source_id, version, offset, limit = (value[k] for k in ("kind", "id", "version", "offset", "limit"))
    if kind == "artifact":
        _selection({k: value[k] for k in ("id", "version", "offset", "limit")})
    elif kind == "dependency":
        _key(source_id, "dependency ID")
        if type(offset) is not int or offset != 0 or type(limit) is not int or limit != DEPENDENCY_PAGE:
            raise SourceError("Invalid dependency excerpt range.")
    else:
        raise SourceError("Unknown source kind.")
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise SourceError("Source references require an exact version.")
    return {key: value[key] for key in _REF_FIELDS}


def _read_keys(ref):
    source = f'{ref["kind"]}:{ref["id"]}'
    fragment = f'bytes:{ref["offset"]}:{ref["limit"]}'
    scope = "hybrid-source-v1:" + _sha([ref["project_id"], source])
    return source, ref["version"], fragment, scope


def _session(store, db, attempt_id, project, *, finished=False):
    run = store._one(db, "attempts", attempt_id)
    task = store._one(db, "tasks", run["task_id"])
    status = "partial" if finished else "running"
    allowed_tasks = {"partial", "verified"} if finished else {"running"}
    if (task["project_id"] != project or task["active_attempt"] != run["id"] or task["revision"] != run["revision"]
            or run["status"] != status or task["status"] not in allowed_tasks):
        raise SourceError("Source handoff is not attached to the current project attempt.")
    return run


def _retained_refs(store, project, attempt_id, inherit):
    if attempt_id is None:
        return set()
    with store._tx() as db:
        run = _session(store, db, attempt_id, project)
        if not all(run[k] for k in ("session_id", "model", "account")):
            return set()
        params = [(attempt_id, run["epoch"])]
        if inherit and run["epoch"] == 0:
            prior = db.execute(
                "SELECT id,epoch,status FROM attempts WHERE task_id=? AND runtime=? AND account=? AND model=? "
                "AND session_id=? AND phase=? AND revision=? AND rowid<(SELECT rowid FROM attempts WHERE id=?) "
                "ORDER BY rowid DESC LIMIT 1",
                (run["task_id"], run["runtime"], run["account"], run["model"], run["session_id"], run["phase"],
                 run["revision"], attempt_id),
            ).fetchone()
            if prior is not None and prior["status"] == "partial":
                params.append((prior["id"], prior["epoch"]))
        return {tuple(row) for aid, epoch in params for row in db.execute(
            "SELECT source,version,fragment,scope FROM reads WHERE attempt_id=? AND epoch=? AND retention='retained'",
            (aid, epoch),
        )}


def _result(entries, refs):
    return {"ready": all(entry["status"] in _READY for entry in entries), "entries": entries, "references": refs}


def artifact_sources(store, project_id, selections, resolve_root, *, cache=None, attempt_id=None, inherit=False):
    """Return exact selected pages, with typed blocking outcomes instead of fallbacks to broader reads.

    A cached/retained hit hashes the selected file again through recheck(), but does not re-extract its text.
    Even inherited retention applies only to the same task, confirmed literal range and backend session.
    """
    if not isinstance(selections, (list, tuple)) or len(selections) > MAX_ARTIFACTS:
        raise SourceError("Choose up to four artifact references.")
    selected = [_selection(sel) for sel in selections]
    if len({(aid, offset, limit) for aid, _, offset, limit in selected}) != len(selected):
        raise SourceError("Duplicate artifact fragment selection.")
    if sum(limit for _, _, _, limit in selected) > MAX_HANDOFF_TEXT:
        raise SourceError("The requested sources exceed the handoff budget.")
    store.get_project(project_id)
    retained = _retained_refs(store, project_id, attempt_id, inherit)
    entries, refs = [], []
    for aid, requested, offset, limit in selected:
        found = artifact_receipt(store, project_id, aid)
        if not found:
            entries.append({"id": aid, "status": "unavailable", "reason": "Source not found in this project."})
            continue
        receipt = found[0]
        version = receipt["version"]
        fragment = _ref("artifact", project_id, aid, version, offset, limit)
        entry = {**fragment, "path": receipt["path"], "size": receipt["size"]}
        if requested is not None and requested != version:
            entries.append({**entry, "status": "changed", "reason": "Selected version does not match the receipt."})
            continue
        key = (*_read_keys(fragment), receipt["scope"], receipt["path"])
        remembered = _read_keys(fragment) in retained
        cached = cache._get(key) if cache is not None else None
        try:
            root = Path(resolve_root(dict(receipt)))
            if not root.is_absolute() or str(root) != receipt["scope"]:
                raise SourceError("Recorded artifact workspace changed.")
            page = cached
            if page is not None or remembered:
                info = artifacts.recheck(root, receipt["path"], version=version)
                if not info["matches"]:
                    raise artifacts.ArtifactChanged("Pinned source changed.")
                size = info["size"]
            else:
                page = artifacts.excerpt(root, receipt["path"], version=version, offset=offset, limit=limit)
                size = page["size"]
            if offset >= size or page is not None and not page["text"]:
                entries.append({**entry, "status": "insufficient", "reason": "Selected range has no text."})
                continue
            if remembered:
                entries.append({**entry, "status": "retained", "has_more": (page or {}).get("has_more"),
                                "next_offset": (page or {}).get("next_offset")})
            else:
                if cache is not None and cached is None:
                    cache._put(key, page)
                entries.append({**entry, "status": "excerpt", "text": page["text"], "has_more": page["has_more"],
                                "next_offset": page["next_offset"], "cache_hit": cached is not None})
            refs.append(fragment)
        except artifacts.ArtifactChanged:
            if cache is not None:
                cache._forget(key)
            entries.append({**entry, "status": "changed",
                            "reason": "Re-register and explicitly select the new version."})
        except (OSError, ValueError, KeyError, TypeError):
            if cache is not None:
                cache._forget(key)
            entries.append({**entry, "status": "unavailable",
                            "reason": "Pinned workspace or text page is unavailable."})
    return _result(entries, refs)


def _checkpoint(store, db, project, task_id):
    row = db.execute("SELECT * FROM tasks WHERE id=? AND project_id=?", (task_id, project)).fetchone()
    if row is None:
        return None, None
    task = dict(row)
    cp = db.execute("SELECT * FROM checkpoints WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (task_id,)).fetchone()
    if (cp is None or cp["revision"] != task["revision"] or cp["attempt_id"] != task["active_attempt"]
            or store._unsettled(db, task_id)):
        return task, None
    scope = store._plan_for_task(db, task)
    if scope is not None:
        try:
            store._expect_task_plan(db, task, scope)
        except ValueError:
            return task, None
    return task, {**dict(cp), "state": json.loads(cp["state"])}


def _recorded_refs(state, project_id):
    sources = state.get("source_references", [])
    if not isinstance(sources, list) or len(sources) > MAX_ARTIFACTS + MAX_DEPENDENCIES:
        raise SourceError("Checkpoint source list is not a bounded reference set.")
    refs = [_validate_ref(value, project_id) for value in sources]
    # A mechanical workflow can carry artifact receipts in its existing snapshot schema.
    if state.get("workflow"):
        try:
            steps = json.loads(state.get("output_excerpt", ""))
            if not isinstance(steps, list) or len(steps) > MAX_DEPENDENCIES:
                raise ValueError
            refs.extend(_validate_ref(
                _ref("artifact", project_id, step["artifact_id"], step["version"], 0, DEFAULT_ARTIFACT_PAGE),
                project_id,
            ) for step in steps if isinstance(step, dict) and step.get("tool") == "artifact.recheck")
        except (TypeError, ValueError, KeyError, RecursionError):
            raise SourceError("Workflow evidence needs a new explicit source check.") from None
    return list({_read_keys(ref): ref for ref in refs}.values())


def _safe_text(state):
    value = state.get("output_excerpt")
    if (not isinstance(value, str) or not value.strip() or len(value) > 16000
            or artifacts._SECRET_TEXT.search(value) or artifacts._BINARY_TEXT.search(value)):
        return None
    try:
        return value if len(value.encode("utf-8")) <= 64000 else None
    except UnicodeError:
        return None


def checkpoint_handoff(store, project_id, task_id):
    """Inspect one current checkpoint; never open a file or authorize an old recorded reference."""
    _key(task_id, "checkpoint task")
    store.get_project(project_id)
    with store._tx() as db:
        task, cp = _checkpoint(store, db, project_id, task_id)
        if task is None or cp is None:
            return None
        state = cp["state"]
        result = {"checkpoint_id": cp["id"], "task_id": task_id, "revision": cp["revision"], "cursor": cp["cursor"],
                  "status": task["status"]}
        try:
            refs = _recorded_refs(state, project_id)
        except SourceError:
            return {**result, "sources_required": True, "reason": "Checkpoint source provenance needs review.",
                    "source_references": []}
        result["source_references"] = refs
        text = _safe_text(state)
        if refs or state.get("workflow"):
            result["sources_required"] = True
        elif text is not None:
            result["output_excerpt"] = _text_prefix(text, 3000)
        return result


def _dependency_version(tid, cp, text):
    return _sha([tid, cp["id"], cp["revision"], cp["cursor"], text])


def _missing_reference(store, db, project, seen, refs, checked, snapshots, verified):
    """Follow only pinned DB lineage; never open a referenced file just because it was mentioned in a checkpoint."""
    for ref in refs:
        if ref["kind"] == "artifact":
            if _read_keys(ref) not in checked:
                return ref, "Select and recheck the source artifacts."
            continue
        tid = ref["id"]
        if tid in seen or len(seen) >= MAX_DEPENDENCIES:
            return ref, "Dependency lineage is cyclic or exceeds the bounded check."
        key = (tid, ref["version"])
        if key in verified:
            continue
        if tid not in snapshots:
            if len(snapshots) >= 2 * MAX_DEPENDENCIES:
                return ref, "Dependency lineage exceeds the bounded check."
            snapshots[tid] = _checkpoint(store, db, project, tid)
        task, cp = snapshots[tid]
        value = _safe_text(cp["state"]) if cp else None
        if (task is None or task["status"] != "verified" or value is None
                or _dependency_version(tid, cp, value) != ref["version"]):
            return ref, "A pinned upstream checkpoint changed or is no longer verified."
        nested = _recorded_refs(cp["state"], project)
        mismatch = _missing_reference(store, db, project, seen | {tid}, nested, checked, snapshots, verified)
        if mismatch:
            return mismatch
        verified.add(key)
    return None


def dependency_sources(store, project_id, task_ids, *, attempt_id=None, inherit=False, verified_refs=()):
    """Return current verified excerpts. verified_refs must come from the current explicit artifact preflight."""
    if not isinstance(task_ids, (list, tuple)) or len(task_ids) > MAX_DEPENDENCIES:
        raise SourceError("Choose up to twelve explicit dependency tasks.")
    selected = [_key(task, "dependency task") for task in task_ids]
    if len(set(selected)) != len(selected):
        raise SourceError("Duplicate dependency selection.")
    if not isinstance(verified_refs, (list, tuple)) or len(verified_refs) > MAX_ARTIFACTS:
        raise SourceError("Invalid source check receipt.")
    checked = set()
    for selected_ref in verified_refs:
        ref = _validate_ref(selected_ref, project_id)
        if ref["kind"] != "artifact":
            raise SourceError("A source check receipt must identify an artifact.")
        checked.add(_read_keys(ref))
    store.get_project(project_id)
    retained = _retained_refs(store, project_id, attempt_id, inherit)
    refs, entries = [], []
    with store._tx() as db:
        snapshots = {tid: _checkpoint(store, db, project_id, tid) for tid in selected}
        verified = set()
        for tid in selected:
            task, cp = snapshots[tid]
            if task is None:
                entries.append({"task_id": tid, "status": "unavailable", "reason": "Dependency not in this project."})
                continue
            entry = {"task_id": tid, "title": _text_prefix(task["title"], 240)}
            if cp is None or task["status"] != "verified":
                entries.append({**entry, "status": "insufficient", "reason": "No current verified checkpoint."})
                continue
            state = cp["state"]
            try:
                refs_needed = _recorded_refs(state, project_id)
                mismatch = _missing_reference(store, db, project_id, {tid}, refs_needed, checked, snapshots, verified)
            except SourceError:
                entries.append({**entry, "status": "insufficient", "reason": "Source provenance is not current."})
                continue
            if mismatch:
                target, reason = mismatch
                entries.append({**entry, "status": "insufficient", "reason": reason, "source_references": [target]})
                continue
            value = _safe_text(state)
            if value is None:
                entries.append({**entry, "status": "insufficient", "reason": "No safe textual evidence excerpt."})
                continue
            version = _dependency_version(tid, cp, value)
            ref = _ref("dependency", project_id, tid, version, 0, DEPENDENCY_PAGE)
            kept = _read_keys(ref) in retained
            page = _text_prefix(value, DEPENDENCY_PAGE)
            entries.append({**entry, **ref, "checkpoint_id": cp["id"], "status": "retained" if kept else "excerpt",
                            "has_more": len(page) < len(value), **({} if kept else {"excerpt": page})})
            refs.append(ref)
    return _result(entries, refs)


def ack_source_reads(store, attempt_id, references, *, retention="summary", expected_epoch=None, session_id=None):
    """Journal metadata only after application-confirmed consumption, never on prepare, failure or cancellation."""
    if retention not in ("summary", "retained") or not isinstance(references, (list, tuple)):
        raise SourceError("Invalid source-read confirmation.")
    if len(references) > MAX_ARTIFACTS + MAX_DEPENDENCIES:
        raise SourceError("Source-read confirmation exceeds the handoff bounds.")
    if expected_epoch is not None and (type(expected_epoch) is not int or expected_epoch < 0):
        raise SourceError("Invalid source-read epoch.")
    with store._tx(True) as db:
        attempt = store._one(db, "attempts", attempt_id)
        task = store._one(db, "tasks", attempt["task_id"])
        run = _session(store, db, attempt_id, task["project_id"], finished=True)
        if expected_epoch is not None and run["epoch"] != expected_epoch:
            raise SourceError("Source-read confirmation is from an earlier context epoch.")
        if retention == "retained" and (
            not session_id or session_id != run["session_id"] or not run["model"] or not run["account"]
            or expected_epoch is None
        ):
            raise SourceError("Only exact confirmed session retention can suppress a future excerpt.")
        rows = {_read_keys(_validate_ref(ref, task["project_id"])) for ref in references}
        db.executemany("INSERT INTO reads VALUES(?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET retention=excluded.retention",
                       ((attempt_id, run["epoch"], *read, retention) for read in sorted(rows)))
        return len(rows)
