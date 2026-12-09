"""Opt-in, project-scoped Markdown memories. The vault is authoritative, not a task store.

Select an existing *absolute* vault directory. Only FreeHand Hybrid/projects/<project>
is scanned. History and competing proposals are private to that directory and never
participate in recall. No model, background watcher, or account access is required.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

_ID = re.compile(r"[0-9a-f]{32}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\Z")
_CATEGORIES = {"decision", "evidence", "fact", "hypothesis", "preference", "role", "skill"}
_STATUSES = {"proposed", "verified", "confirmed", "hypothesis", "retired", "disabled", "superseded"}
_INACTIVE = {"retired", "disabled", "superseded"}
_FIELDS = ("id", "project_id", "category", "source", "status", "applies_to", "supersedes", "updated_at")
_MARKER = b"---\nfreehand_schema: 1\n"
_MAX_BYTES = 128 * 1024
_MAX_ENTRIES = 10000
_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
    r"|\b(?:authorization|proxy-authorization|set-cookie|cookie)\s*:\s*\S+"
    r"|\b(?:access[_ -]?token|refresh[_ -]?token|api[_ -]?key|client[_ -]?secret|password)"
    r"""\s*["']?\s*[:=]\s*["']?[^\s"',}{]+"""
    r"|\b(?:sk-(?:ant-|proj-)?[\w-]{20,}|gh[pousr]_[A-Za-z0-9]{20,})",
    re.I,
)


class MemoryConflict(ValueError):
    """A stale or ambiguous write. The current note is not silently replaced."""

    def __init__(self, message, *, current_version=None, proposal=None):
        super().__init__(message)
        self.current_version = current_version
        self.proposal = proposal  # Relative path to the uncommitted candidate, when available.


def _id(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid memory id")
    return value


def _version(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ValueError("expected an exact content version")
    return value


def _project(value):
    if not isinstance(value, str) or not _PROJECT.fullmatch(value):
        raise ValueError("invalid memory project")
    return value


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _fdflags():
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("vault memory requires POSIX no-follow filesystem support")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextlib.contextmanager
def _dir(parent, name, *, create=False):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, _fdflags(), dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _plain(fd, name):
    """Never dereference symlinks or hard-linked files. Probe the marker before the body."""
    f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(f, "rb") as stream:
        st = os.fstat(f)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError("memory is not a regular file with one link")
        prefix = stream.read(len(_MARKER))
        if prefix != _MARKER:
            return None
        if st.st_size > _MAX_BYTES:
            raise ValueError("note exceeds size limit")
        data = prefix + stream.read(_MAX_BYTES + 1 - len(prefix))
        if len(data) > _MAX_BYTES:
            raise ValueError("note exceeds size limit")
        return data


def _new_file(fd, name, data):
    raw = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(raw, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(raw)


def _publish_new(fd, name, data):
    # No observer sees partial writes, and a concurrent file is never overwritten.
    temp = ".freehand-new-" + uuid.uuid4().hex
    _new_file(fd, temp, data)
    try:
        os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=fd)
    os.fsync(fd)


def _exchange(fd, left, right):
    # POSIX rename() cannot provide conditional replacement: it discards a racing edit.
    # Swap preserves the displaced inode so we can inspect/restore it before any unlink.
    if sys.platform == "darwin":
        symbol = "renameatx_np"
    elif sys.platform.startswith("linux"):
        symbol = "renameat2"
    else:
        raise OSError("atomic vault updates are not supported on this platform")
    fn = getattr(ctypes.CDLL(None, use_errno=True), symbol, None)
    if fn is None:
        raise OSError("atomic vault file exchange is unavailable")
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    if fn(fd, os.fsencode(left), fd, os.fsencode(right), 2) != 0:  # RENAME_SWAP / RENAME_EXCHANGE
        num = ctypes.get_errno()
        raise OSError(num, os.strerror(num))


def _parse(data):
    if data is None or not data.startswith(_MARKER):
        return None
    head, end, tail = data[len(_MARKER):].partition(b"\n---\n")
    if not end or len(head) > 8192:
        return None
    fields = {}
    try:
        for line in head.decode("utf-8").splitlines():
            key, sep, val = line.partition(":")
            if not sep or key not in _FIELDS or key in fields:
                return None
            val = val.strip()
            fields[key] = json.loads(val) if val.startswith('"') else val
        if set(fields) != set(_FIELDS) or not all(isinstance(v, str) for v in fields.values()):
            return None
        _id(fields["id"])
        _project(fields["project_id"])
        if fields["category"] not in _CATEGORIES or fields["status"] not in _STATUSES:
            return None
        fields["body"] = tail.decode("utf-8")
        # A manual editor can add a credential after our validation. Do not index,
        # archive or send such contents to an agent just because the schema matches.
        if _SECRET.search("\n".join(fields.values())) or "\0" in fields["body"]:
            return None
    except (UnicodeError, ValueError):
        return None
    fields["version"] = _hash(data)
    return fields


def _render(note):
    for field in _FIELDS:
        value = note[field]
        if not isinstance(value, str) or len(value) > 1024 or "\n" in value or "\r" in value or "\0" in value:
            raise ValueError(f"invalid memory metadata: {field}")
    if note["category"] not in _CATEGORIES or note["status"] not in _STATUSES:
        raise ValueError("unsupported memory category or status")
    if not isinstance(note["body"], str) or not note["body"].strip() or not note["source"].strip():
        raise ValueError("memory body and provenance are required")
    header = "\n".join(f"{key}: {json.dumps(note[key], ensure_ascii=False)}" for key in _FIELDS)
    text = header + "\n---\n" + note["body"]
    if "\0" in text or _SECRET.search(text):
        raise ValueError("credential-like or binary data cannot be saved as memory")
    data = _MARKER + text.encode("utf-8")
    if len(data) > _MAX_BYTES:
        raise ValueError("note exceeds size limit")
    return data


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class VaultMemory:
    """Reads discover current Markdown every time; there is no stale index to repopulate the vault."""

    directory = "FreeHand Hybrid"

    def __init__(self, vault):
        self.vault = Path(vault)
        if not self.vault.is_absolute() or ".." in self.vault.parts or self.vault == Path("/"):
            raise ValueError("choose an existing absolute vault directory, not a filesystem root")
        with self._vault():
            pass

    @contextlib.contextmanager
    def _vault(self):
        # Walk by descriptor to exclude symlinked ancestors, including future replacements.
        with contextlib.ExitStack() as stack:
            fd = stack.enter_context(_dir(None, "/"))
            for part in self.vault.parts[1:]:
                fd = stack.enter_context(_dir(fd, part))
            yield fd

    @contextlib.contextmanager
    def _area(self, project, *, write=False, create=False):
        import fcntl  # No POSIX project lock or no-follow support => do not write.

        _project(project)
        with contextlib.ExitStack() as stack:
            fd = stack.enter_context(self._vault())
            for part in (self.directory, "projects", project):
                fd = stack.enter_context(_dir(fd, part, create=create))
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            yield fd

    @staticmethod
    def _scan(root, project):
        count = 0
        for path, dirs, names, fd in os.fwalk(".", dir_fd=root, follow_symlinks=False):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            if len(Path(path).parts) > 32:
                raise ValueError("managed memory folder exceeds nesting limit")
            count += len(dirs) + len(names)
            if count > _MAX_ENTRIES:
                raise ValueError("managed memory folder exceeds scan limit")
            for name in sorted(names):
                if name.startswith(".") or not name.lower().endswith(".md"):
                    continue
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    continue
                try:
                    data = _plain(fd, name)
                except FileNotFoundError:
                    continue
                except OSError as error:
                    if error.errno == errno.ELOOP:
                        continue
                    raise
                item = _parse(data)
                if item and item["project_id"] == project:
                    rel = Path(path) / name
                    item["path"] = str(Path(VaultMemory.directory, "projects", project, rel))
                    yield item, data, rel

    @staticmethod
    def _one(root, project, note_id):
        _id(note_id)
        found = [row for row in VaultMemory._scan(root, project) if row[0]["id"] == note_id]
        if len(found) > 1:
            raise MemoryConflict("duplicate stable note id; resolve the copies before use")
        if not found:
            raise KeyError("memory is missing, moved outside this project, or invalid")
        return found[0]

    @staticmethod
    def _snapshot(fd, note_id, data, kind=".history"):
        version = _hash(data)
        with _dir(fd, kind, create=True) as base, _dir(base, note_id, create=True) as folder:
            try:
                _publish_new(folder, version + ".md", data)
            except FileExistsError:
                if _plain(folder, version + ".md") != data:
                    raise MemoryConflict("immutable memory snapshot is invalid") from None
        return str(Path(kind, note_id, version + ".md"))

    def list(self, project_id, *, query="", include_inactive=False):
        """Derived index rebuilt on access. Search is deterministic and scoped; bodies read by ID."""
        _project(project_id)
        if not isinstance(query, str) or len(query) > 1024:
            raise ValueError("invalid memory query")
        try:
            area = self._area(project_id)
            with contextlib.ExitStack() as stack:
                try:
                    root = stack.enter_context(area)
                except FileNotFoundError:
                    return []
                notes, ids = [], set()
                for note, _, _ in self._scan(root, project_id):
                    if note["id"] in ids:
                        raise MemoryConflict("duplicate stable note id; resolve the copies before use")
                    ids.add(note["id"])
                    if not include_inactive and note["status"] in _INACTIVE:
                        continue
                    if query.casefold() not in "\n".join(note.values()).casefold():
                        continue
                    notes.append({k: v for k, v in note.items() if k != "body"})
                return sorted(notes, key=lambda n: (n["updated_at"], n["id"]), reverse=True)
        except FileNotFoundError as exc:
            raise MemoryConflict("vault changed while indexing; retry") from exc

    def read(self, project_id, note_id):
        """Exact lookup includes inactive notes so an explicit audit can still inspect them."""
        with self._area(project_id) as root:
            return self._one(root, project_id, note_id)[0]

    def create(self, project_id, *, category, body, source, status="proposed", applies_to="", supersedes=None):
        if supersedes is not None:
            _version(supersedes)
        note = dict(id=uuid.uuid4().hex, project_id=_project(project_id), category=category, body=body,
                    source=source, status=status, applies_to=applies_to, supersedes=supersedes or "", updated_at=_now())
        data = _render(note)
        with self._area(project_id, write=True, create=True) as root:
            # Identical candidate retries are idempotent; different evidence stays separate.
            compared = ("category", "body", "source", "status", "applies_to", "supersedes")
            for old, _, _ in self._scan(root, project_id):
                if all(old[k] == note[k] for k in compared):
                    return old
            self._snapshot(root, note["id"], data)
            name = note["id"] + ".md"
            _publish_new(root, name, data)
            return dict(note, version=_hash(data), path=str(Path(self.directory, "projects", project_id, name)))

    def update(self, project_id, note_id, *, expected_version, body, source, status=None, applies_to=None):
        _version(expected_version)
        with self._area(project_id, write=True) as root:
            old, before, path = self._one(root, project_id, note_id)
            note = dict(old, body=body, source=source, status=old["status"] if status is None else status,
                        applies_to=old["applies_to"] if applies_to is None else applies_to,
                        supersedes=expected_version, updated_at=_now())
            data = _render(note)

            def conflict(reason):
                proposal = self._snapshot(root, note_id, data, kind=".proposals")
                return MemoryConflict(reason, current_version=old["version"],
                                      proposal=str(Path(self.directory, "projects", project_id, proposal)))

            if old["version"] != expected_version:
                raise conflict("source changed; candidate saved separately and current note not overwritten")
            if all(old[k] == note[k] for k in ("body", "source", "status", "applies_to")):
                return old
            self._snapshot(root, note_id, before)
            with contextlib.ExitStack() as stack:
                parent = root
                for part in path.parent.parts:
                    parent = stack.enter_context(_dir(parent, part))
                name = path.name
                slot = ".freehand-exchange-" + uuid.uuid4().hex
                _new_file(parent, slot, data)
                try:
                    _exchange(parent, slot, name)
                except OSError as err:
                    os.unlink(slot, dir_fd=parent)
                    if err.errno == errno.ENOENT:
                        raise conflict("source moved or was deleted; candidate was not installed") from err
                    raise
                # After a swap failure to read any displaced data is also a conflict.
                def matches(filename, expected):
                    try:
                        return _plain(parent, filename) == expected
                    except (OSError, ValueError):
                        return False

                if not matches(slot, before):
                    # Preserve a human edit even if it arrived exactly between scan and swap.
                    if matches(name, data):
                        try:
                            _exchange(parent, name, slot)
                        except OSError:
                            pass  # Never unlink an object we cannot identify.
                    if matches(slot, data):
                        os.unlink(slot, dir_fd=parent)
                    raise conflict("source changed during publication; preserved competing contents")
                os.unlink(slot, dir_fd=parent)
                os.fsync(parent)
            self._snapshot(root, note_id, data)
            return dict(note, version=_hash(data))

    def history(self, project_id, note_id):
        """Explicit history only; never used as current data or as fallback after deletion."""
        _id(note_id)
        result = []
        with self._area(project_id) as root, _dir(root, ".history") as base, _dir(base, note_id) as folder:
            for filename in os.listdir(folder):
                if not filename.endswith(".md") or not _HASH.fullmatch(filename[:-3]):
                    continue
                note = self._historical(folder, filename[:-3], project_id, note_id)
                result.append({k: v for k, v in note.items() if k != "body"})
        return sorted(result, key=lambda item: (item["updated_at"], item["version"]), reverse=True)

    @staticmethod
    def _historical(folder, version, project, note_id):
        note = _parse(_plain(folder, _version(version) + ".md"))
        if not note or note["version"] != version or note["project_id"] != project or note["id"] != note_id:
            raise MemoryConflict("memory revision failed provenance verification")
        return note

    def rollback(self, project_id, note_id, *, version, expected_version, source):
        """Create a new revision; never resurrect deleted notes or conceal which source was restored."""
        _id(note_id)
        if not isinstance(source, str) or not source.strip():
            raise ValueError("rollback source is required")
        with self._area(project_id) as root, _dir(root, ".history") as base, _dir(base, note_id) as folder:
            old = self._historical(folder, version, project_id, note_id)
        return self.update(project_id, note_id, expected_version=expected_version, body=old["body"],
                           status=old["status"], applies_to=old["applies_to"], source=f"{source} (restored {version})")


def handoff_context(checkpoint, *, project_id, stable_rules, recent_refs=(), changes=(), same_session=False,
                    session_id=None, context_version=None, applied_through=None):
    """Prepare *outer* input, never model-internal state or an estimate of billed tokens.

    Changes have positive monotonic position, project_id, kind and value. The caller owns their
    atomic delivery cursor. Only an explicit matching, retained session with the same rules
    can omit the baseline. Source pointers, not a global "read" flag, travel across boundaries.
    """
    _project(project_id)
    if not isinstance(checkpoint, dict) or checkpoint.get("project_id") != project_id:
        raise ValueError("checkpoint belongs to a different project")
    if not isinstance(stable_rules, str):
        raise ValueError("stable rules must be text")
    prefix_hash = _hash(stable_rules.encode("utf-8"))
    cursor = checkpoint.get("event_position")
    if type(cursor) is not int or cursor < 0:
        raise ValueError("checkpoint needs a valid event position")
    same = (same_session and bool(session_id) and session_id == checkpoint.get("session_id")
            and context_version is not None and context_version == checkpoint.get("context_version")
            and prefix_hash == checkpoint.get("rules_version")
            and type(applied_through) is int and applied_through >= cursor)
    after = applied_through if same else cursor
    keys = ("goal", "deliverables", "acceptance", "constraints", "instruction_version", "facts", "hypotheses",
            "decisions", "artifacts", "verification", "blocked", "unresolved", "next_steps", "environment",
            "actions", "evidence", "memory_refs", "corrections")
    base = {k: checkpoint[k] for k in keys if k in checkpoint}
    if not same and (not base.get("goal") or "instruction_version" not in base):
        raise ValueError("new context needs an explicit goal and instruction version")
    ordered = {}
    for item in changes:
        if not isinstance(item, dict) or item.get("project_id") != project_id:
            raise ValueError("foreign or malformed change")
        pos = item.get("position")
        if type(pos) is not int or pos < 1 or not item.get("kind") or "value" not in item:
            raise ValueError("invalid change")
        event = {k: item[k] for k in ("position", "kind", "value")}
        if pos in ordered and ordered[pos] != event:
            raise MemoryConflict("two distinct changes share a position")
        ordered[pos] = event
    delta = [ordered[p] for p in sorted(ordered) if p > after]
    refs = []
    for ref in recent_refs:
        if not isinstance(ref, dict) or ref.get("project_id") != project_id or not ref.get("id"):
            raise ValueError("recent record is unscoped or unavailable")
        refs.append({k: ref[k] for k in ("id", "version", "locator") if k in ref})
    result = {"mode": "incremental" if same else "baseline", "project_id": project_id,
              "changes": delta, "rules_version": prefix_hash, "through": delta[-1]["position"] if delta else after}
    if not same:
        result.update(stable_rules=stable_rules, state=base, recent_refs=refs)
    return result


def vault_request(vault_path, project_id, action, data):
    """Small adapter for a trusted, authenticated local client.

    The host must authorize project access and get vault_path from local configuration,
    never this request. Its read route must allow only list/read/history and its write
    route only create/update/rollback. A conflict is not permission to retry blindly.
    """
    if not isinstance(data, dict):
        raise ValueError("memory request must be an object")
    if any(k in data for k in ("vault", "vault_path", "path", "directory")):
        raise ValueError("memory requests cannot set a filesystem location")
    _project(project_id)
    service = VaultMemory(vault_path)
    if action == "list":
        return {"notes": service.list(project_id, query=data.get("q", ""))}
    if action == "read":
        return {"note": service.read(project_id, _id(data.get("id")))}
    if action == "history":
        return {"history": service.history(project_id, _id(data.get("id")))}
    if action == "rollback":
        note = service.rollback(project_id, _id(data.get("id")), version=_version(data.get("version")),
                                expected_version=_version(data.get("expected_version")), source=_source(data))
        return {"note": note}
    if action == "create":
        note = service.create(project_id, category=data.get("category", "fact"), status=data.get("status", "proposed"),
                              body=data.get("body"), source=_source(data), applies_to=data.get("applies_to", ""))
        return {"note": note}
    if action == "update":
        note = service.update(project_id, _id(data.get("id")), expected_version=_version(data.get("expected_version")),
                              body=data.get("body"), source=_source(data), status=data.get("status"),
                              applies_to=data.get("applies_to"))
        return {"note": note}
    raise ValueError("unknown memory action")


def _source(data):
    value = data.get("source")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("source is required")
    return value
