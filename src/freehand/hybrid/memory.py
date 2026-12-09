"""Opt-in, project-scoped Markdown memories. The vault is authoritative, not a task store.

Select an existing *absolute* vault directory. Only FreeHand Hybrid/projects/<project>
is scanned. History, competing proposals and staged maintenance reviews never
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
from datetime import date, datetime, timedelta, timezone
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
_REVIEW_PENDING = 32
_REVIEW_CLOSED = 64
_REVIEW_BYTES = 160 * 1024
_REVIEW_ACTIONS = {"pending", "publishing", "applied", "rejected", "dismissed"}
_AUTO_CATEGORIES = {"evidence", "fact", "hypothesis", "skill"}
_AUTO_TRIGGERS = {"verified_result", "user_correction"}
_AUTO_CAP = 8
_AUTO_RETENTION_DAYS = 7
_AUTO_RECEIPT_BYTES = 256 * 1024
_AUTO_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,179}\Z")
_AUTO_REVIEWER = "verified memory maintenance"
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
            current = self._one(root, project_id, note_id)
            old = current[0]
            note = dict(old, body=body, source=source, status=old["status"] if status is None else status,
                        applies_to=old["applies_to"] if applies_to is None else applies_to,
                        supersedes=expected_version, updated_at=_now())
            return self._update_note(root, current, note)

    def _update_note(self, root, current, note, *, retain_conflict=True):
        old, before, path = current
        project, note_id = old["project_id"], old["id"]
        data = _render(note)

        def conflict(reason):
            candidate = None
            if retain_conflict:
                relative = self._snapshot(root, note_id, data, kind=".proposals")
                candidate = str(Path(self.directory, "projects", project, relative))
            return MemoryConflict(reason, current_version=old["version"], proposal=candidate)

        if old["version"] != note["supersedes"]:
            extra = "; candidate saved separately" if retain_conflict else ""
            raise conflict("source changed; current note not overwritten" + extra)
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

            def matches(filename, expected):
                try:
                    return _plain(parent, filename) == expected
                except (OSError, ValueError):
                    return False

            if not matches(slot, before):
                # Do not discard a human edit arriving between scan and swap.
                if matches(name, data):
                    try:
                        _exchange(parent, name, slot)
                    except OSError:
                        pass  # Leave the displaced inode recoverable if it cannot be restored.
                if matches(slot, data):
                    os.unlink(slot, dir_fd=parent)
                raise conflict("source changed during publication; preserved competing contents")
            os.unlink(slot, dir_fd=parent)
            os.fsync(parent)
        self._snapshot(root, note_id, data)
        return dict(note, version=_hash(data))

    def stage_candidate(self, project_id, *, kind, body, source, evidence, category=None, note_id=None,
                        expected_version=None, status=None, applies_to=None, reason=""):
        """Stage explicit curated evidence; never source raw runs or alter current Markdown."""
        _project(project_id)
        if kind == "create":
            if note_id is not None or expected_version is not None:
                raise ValueError("create candidate expects no existing note or base")
            payload = _review_payload(project_id, kind, body, source, evidence, category, None, None,
                                      status if status is not None else "proposed",
                                      applies_to if applies_to is not None else "", reason)
        elif kind == "update":
            _id(note_id)
            _version(expected_version)
        else:
            raise ValueError("unknown candidate kind")
        with self._area(project_id, write=True, create=kind == "create") as root:
            if kind == "update":
                current = self._one(root, project_id, note_id)[0]
                if current["version"] != expected_version:
                    raise MemoryConflict("candidate base no longer matches", current_version=current["version"])
                if category is not None and category != current["category"]:
                    raise ValueError("a candidate cannot change the category of a note")
                payload = _review_payload(project_id, kind, body, source, evidence, current["category"],
                                          note_id, expected_version, current["status"] if status is None else status,
                                          current["applies_to"] if applies_to is None else applies_to, reason)
            digest = _review_digest(payload)
            with _dir(root, ".review", create=True) as queue:
                try:
                    old = _read_review(queue, project_id, digest)
                except KeyError:
                    pass
                else:
                    return _show_review(old)
                records = _all_reviews(queue, project_id)
                if sum(row["status"] in {"pending", "publishing"} for row in records) >= _REVIEW_PENDING:
                    raise ValueError("candidate queue is full; review or dismiss existing candidates first")
                row = dict(payload=payload, digest=digest, created_at=_now(), status="pending",
                           reviewer=None, reviewed_at=None, result_version=None, resolved_at=None, resolved_by=None)
                _save_review(queue, row, initial=True)
                return _show_review(row)

    def list_candidates(self, project_id):
        """List staged own-project candidates and retained receipts without reading a history transcript."""
        with contextlib.ExitStack() as stack:
            try:
                root = stack.enter_context(self._area(project_id))
                queue = stack.enter_context(_dir(root, ".review"))
            except FileNotFoundError:
                return []
            rows = sorted(_all_reviews(queue, project_id), key=lambda x: (x["created_at"], x["digest"]), reverse=True)
            return [_show_review(row, detail=False) for row in rows]

    def read_candidate(self, project_id, candidate_id):
        _version(candidate_id)
        with self._review_area(project_id) as (_, queue):
            return _show_review(_read_review(queue, project_id, candidate_id))

    @contextlib.contextmanager
    def _review_area(self, project_id, *, write=False):
        with contextlib.ExitStack() as stack:
            try:
                root = stack.enter_context(self._area(project_id, write=write))
                queue = stack.enter_context(_dir(root, ".review"))
            except FileNotFoundError:
                raise KeyError("candidate does not exist in this project") from None
            yield root, queue

    def apply_candidate(self, project_id, candidate_id, *, expected_digest, reviewer):
        """Explicit CAS approval. A retry of ambiguous publication never writes the Markdown again."""
        reviewer = _review_action(candidate_id, expected_digest, reviewer)
        with self._review_area(project_id, write=True) as (root, queue):
            row = _read_review(queue, project_id, candidate_id)
            note_id = _review_note_id(row["payload"], candidate_id)
            current = self._current_optional(root, project_id, note_id)
            note = current[0] if current else None
            if row["status"] == "applied":
                result = note if note and note["version"] == row["result_version"] else None
                return {"candidate": _show_review(row), "note": result}
            if row["status"] in {"rejected", "dismissed"}:
                raise MemoryConflict("candidate was already closed without approval")
            if row["status"] == "publishing":
                if note is None or note["version"] != row["result_version"]:
                    raise MemoryConflict("publication is uncertain; reconcile current Markdown, do not retry blindly")
                self._snapshot(root, note_id, current[1])
                _close_review(queue, project_id, row, "applied", reviewer)
                return {"candidate": _show_review(row), "note": note}

            payload = row["payload"]
            if payload["kind"] == "create":
                if note or self._has_history(root, note_id):
                    raise MemoryConflict("candidate note already exists or was previously removed; will not recreate")
            elif note is None or note["version"] != payload["base_version"]:
                raise MemoryConflict("candidate base changed; current Markdown not overwritten",
                                     current_version=note["version"] if note else None)

            stamp = _now()
            proposed = _review_note(payload, candidate_id, stamp)
            data = _render(proposed)
            same = note and all(proposed[k] == note[k] for k in ("body", "source", "status", "applies_to"))
            row.update(reviewer=reviewer, reviewed_at=stamp, result_version=note["version"] if same else _hash(data))
            if same:
                _close_review(queue, project_id, row, "applied", reviewer)
                return {"candidate": _show_review(row), "note": note}

            # Record the intent durably first. If either write is interrupted, a human
            # can confirm the exact resulting version, but no recovery path repeats it.
            row["status"] = "publishing"
            _save_review(queue, row)
            if current is None:
                name = note_id + ".md"
                with _dir(root, ".history", create=True) as archive, _dir(archive, note_id, create=True):
                    # A tombstone prevents recreation after review receipts are pruned.
                    os.fsync(archive)
                    os.fsync(root)
                _publish_new(root, name, data)
                self._snapshot(root, note_id, data)
                result = dict(proposed, version=row["result_version"],
                              path=str(Path(self.directory, "projects", project_id, name)))
            else:
                result = self._update_note(root, current, dict(proposed, path=note["path"]), retain_conflict=False)
            if result["version"] != row["result_version"]:
                raise MemoryConflict("unexpected published version; reconcile current Markdown")
            _close_review(queue, project_id, row, "applied", reviewer)
            return {"candidate": _show_review(row), "note": result}

    def reject_candidate(self, project_id, candidate_id, *, expected_digest, reviewer):
        reviewer = _review_action(candidate_id, expected_digest, reviewer)
        with self._review_area(project_id, write=True) as (root, queue):
            row = _read_review(queue, project_id, candidate_id)
            if row["status"] == "applied":
                raise MemoryConflict("candidate was applied; undo through versioned rollback")
            if row["status"] == "publishing":
                current = self._current_optional(root, project_id, _review_note_id(row["payload"], candidate_id))
                if current and current[0]["version"] == row["result_version"]:
                    raise MemoryConflict("publication is visible; confirm it before considering rollback")
                _close_review(queue, project_id, row, "dismissed", reviewer)
            elif row["status"] == "pending":
                _close_review(queue, project_id, row, "rejected", reviewer)
            return _show_review(row)

    @staticmethod
    def _current_optional(root, project, note_id):
        try:
            return VaultMemory._one(root, project, note_id)
        except KeyError:
            return None

    @staticmethod
    def _has_history(root, note_id):
        try:
            with _dir(root, ".history") as base, _dir(base, note_id):
                return True
        except FileNotFoundError:
            return False

    def maintain(self, project_id, *, enabled=False, trigger=None, event_id=None, task_id=None,
                 evidence=(), candidates=(), max_daily_writes=3):
        """Apply bounded, versioned ordinary notes from a verified *host* event.

        The trusted caller checks that evidence belongs to the currently verified
        task and supplies only explicit extracted findings. Never expose this as a
        worker tool or populate it with a raw transcript. No model or timer is used.
        """
        _project(project_id)
        if enabled is not True:
            return _maintenance_result("disabled")
        if type(max_daily_writes) is not int or not 0 <= max_daily_writes <= _AUTO_CAP:
            raise ValueError("invalid automatic memory write cap")
        if not isinstance(trigger, str) or trigger not in _AUTO_TRIGGERS:
            raise ValueError("automatic maintenance requires a verified completion or correction")
        if not all(isinstance(item, str) and _AUTO_ID.fullmatch(item) for item in (event_id, task_id)):
            raise ValueError("invalid maintenance event or task ID")
        if not isinstance(candidates, (list, tuple)) or len(candidates) > 3:
            raise ValueError("provide up to three explicit maintenance candidates")
        if not candidates:
            return _maintenance_result("no_candidates")
        refs = _maintenance_evidence(task_id, evidence)
        event = _hash(_review_json([project_id, trigger, task_id, event_id]))
        prepared = [_maintenance_candidate(project_id, item, refs, event) for item in candidates]
        # One observed event has one immutable candidate bundle. Unknown outcomes
        # stay visible; no background retry can reinvoke writes or recreate a note.
        distinct = {_review_digest(item): item for item in prepared}
        digest = _hash(_review_json(sorted(distinct)))
        if max_daily_writes == 0:
            return _maintenance_result("budget_exhausted")
        day = _now()[:10]
        with self._maintenance_area(project_id) as journal:
            state = _maintenance_load(journal, day)
            if day < state["day"]:
                return _maintenance_result("blocked", reason="clock_moved_back")
            rows = state["entries"]
            if event in rows:
                prior = rows[event]
                if prior["digest"] != digest:
                    raise MemoryConflict("maintenance event was already bound to a different candidate bundle")
                return _maintenance_result("replayed", previous_status=prior["status"], results=prior["results"])
            spent = sum(row["reserved"] for row in rows.values() if row["day"] == day)
            if spent + len(distinct) > max_daily_writes:
                return _maintenance_result("budget_exhausted")
            cutoff = (date.fromisoformat(day) - timedelta(days=_AUTO_RETENTION_DAYS - 1)).isoformat()
            rows = {key: row for key, row in rows.items() if row["day"] >= cutoff}
            entry = dict(digest=digest, day=day, reserved=len(distinct), status="in_progress", results=[])
            rows[event] = entry
            state = dict(day=day, entries=rows)
            # Reserve every attempted write before touching a candidate or its Markdown.
            _maintenance_save(journal, state)
            for key in sorted(distinct):
                result = self._apply_maintenance(project_id, distinct[key], refs)
                entry["results"].append(result)
                _maintenance_save(journal, state)
            writes = sum(row["status"] == "applied" for row in entry["results"])
            deferred = any(row["status"] in {"blocked", "uncertain"} for row in entry["results"])
            if deferred:
                entry["status"] = "partial" if writes else "blocked"
            else:
                entry["status"] = "applied" if writes else "no_change"
            _maintenance_save(journal, state)
            return _maintenance_result(entry["status"], writes=writes, results=entry["results"])

    @contextlib.contextmanager
    def _maintenance_area(self, project):
        import fcntl

        _project(project)
        # Use a separate directory lock: the review and note writers acquire the
        # project lock and must never call back into the maintenance journal.
        with contextlib.ExitStack() as stack:
            fd = stack.enter_context(self._vault())
            for part in (self.directory, "projects", project, ".maintenance"):
                fd = stack.enter_context(_dir(fd, part, create=True))
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd

    def _apply_maintenance(self, project, item, evidence):
        note_id, base = item["note_id"], item["base_version"]
        staged = None
        try:
            if item["kind"] == "update":
                current = self.read(project, note_id)
                scope = current["applies_to"] if item["inherit_scope"] else item["applies_to"]
                if current["status"] in _INACTIVE | {"confirmed"} or current["applies_to"] != scope:
                    return {"status": "blocked", "reason": "protected_or_changed_scope", "note_id": note_id}
                item = dict(item, applies_to=scope)
                if current["version"] != base or current["category"] != item["category"]:
                    return {"status": "blocked", "reason": "stale_base", "note_id": note_id}
                if item["body"] == current["body"] and item["proposed_status"] == current["status"]:
                    return {"status": "unchanged", "note_id": note_id}
            else:
                with self._area(project) as root:
                    for existing, _, _ in self._scan(root, project):
                        keys = ("body", "category", "applies_to")
                        if all(item[k] == existing[k] for k in keys):
                            return {"status": "unchanged", "note_id": existing["id"]}
            staged = self.stage_candidate(project, kind=item["kind"], category=item["category"], body=item["body"],
                                          source=item["source"], evidence=evidence, note_id=note_id,
                                          expected_version=base, status=item["proposed_status"],
                                          applies_to=item["applies_to"], reason=item["reason"])
            ref = staged["id"]
            if staged["status"] != "pending":
                return {"status": "blocked", "reason": "candidate_already_reviewed", "candidate_id": ref}
            result = self.apply_candidate(project, ref, expected_digest=staged["digest"], reviewer=_AUTO_REVIEWER)
            note = result["note"]
            if not note or result["candidate"]["reviewer"] != _AUTO_REVIEWER:
                return {"status": "unchanged", "candidate_id": ref}
            return {"status": "applied", "candidate_id": ref, "note_id": note["id"], "version": note["version"]}
        except (KeyError, ValueError, OSError) as error:
            ref = staged["id"] if staged else None
            state = "uncertain" if isinstance(error, OSError) else "blocked"
            if ref:
                with contextlib.suppress(OSError, ValueError, KeyError):
                    if self.read_candidate(project, ref)["status"] == "publishing":
                        state = "uncertain"
            return {"status": state, "reason": "publication_needs_review" if state == "uncertain" else "not_published",
                    "candidate_id": ref}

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


def _review_text(value, field, limit, *, blank=False, multiline=False):
    if (not isinstance(value, str) or len(value) > limit or "\0" in value
            or (not blank and not value.strip()) or (not multiline and ("\n" in value or "\r" in value))):
        raise ValueError(f"invalid candidate {field}")
    if _SECRET.search(value):
        raise ValueError("credential-like data cannot be saved as a candidate")
    return value if multiline else value.strip()


def _review_payload(project, kind, body, source, evidence, category, note_id, base, status, applies_to, reason):
    _project(project)
    if kind == "update":
        _id(note_id)
        _version(base)
    elif kind != "create" or note_id is not None or base is not None:
        raise ValueError("invalid candidate operation or base")
    if not isinstance(category, str) or category not in _CATEGORIES:
        raise ValueError("unsupported candidate category")
    if not isinstance(status, str) or status not in _STATUSES:
        raise ValueError("unsupported candidate status")
    if not isinstance(evidence, (list, tuple)) or not 1 <= len(evidence) <= 8:
        raise ValueError("provide one to eight explicit source references")
    refs = sorted({_review_text(ref, "evidence reference", 240) for ref in evidence})
    payload = dict(project_id=project, kind=kind, note_id=note_id, base_version=base, category=category,
                   body=_review_text(body, "body", 16000, multiline=True), source=_review_text(source, "source", 600),
                   evidence=refs, proposed_status=status,
                   applies_to=_review_text(applies_to, "scope", 800, blank=True),
                   reason=_review_text(reason, "reason", 800, blank=True))
    # Validate the exact note shape including its source property before saving a draft.
    _render(_review_note(payload, "0" * 64, "candidate"))
    return payload


def _review_note_id(payload, digest):
    return payload["note_id"] or _hash(b"freehand-memory-review:" + digest.encode("ascii"))[:32]


def _review_note(payload, digest, stamp):
    refs = json.dumps(payload["evidence"], ensure_ascii=False, separators=(",", ":"))
    source = f"{payload['source']} | evidence: {refs}"
    return dict(id=_review_note_id(payload, digest), project_id=payload["project_id"], category=payload["category"],
                body=payload["body"], source=source, status=payload["proposed_status"],
                applies_to=payload["applies_to"], supersedes=payload["base_version"] or "", updated_at=stamp)


def _review_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _review_digest(payload):
    return _hash(_review_json(payload))


def _review_action(candidate_id, expected_digest, reviewer):
    if _version(candidate_id) != _version(expected_digest):
        raise MemoryConflict("review digest does not match the selected candidate")
    return _review_text(reviewer, "reviewer", 200)


def _read_review(fd, project, digest):
    name = _version(digest) + ".json"
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        raise KeyError("candidate does not exist in this project") from None
    with os.fdopen(handle, "rb") as stream:
        stat_result = os.fstat(handle)
        if not stat.S_ISREG(stat_result.st_mode) or stat_result.st_nlink != 1 or stat_result.st_size > _REVIEW_BYTES:
            raise MemoryConflict("invalid candidate file")
        data = stream.read(_REVIEW_BYTES + 1)
    try:
        if len(data) > _REVIEW_BYTES:
            raise ValueError("candidate exceeds size limit")
        row = json.loads(data)
        payload = row["payload"]
        expected = _review_payload(payload["project_id"], payload["kind"], payload["body"], payload["source"],
                                   payload["evidence"], payload["category"], payload["note_id"],
                                   payload["base_version"], payload["proposed_status"], payload["applies_to"],
                                   payload["reason"])
        if (expected != payload or payload["project_id"] != project or row["digest"] != digest
                or _review_digest(payload) != digest or row["status"] not in _REVIEW_ACTIONS):
            raise ValueError("candidate scope or fingerprint changed")
        _review_text(row["created_at"], "creation time", 80)
        closed = row["status"] in {"applied", "rejected", "dismissed"}
        attempted = row["status"] in {"publishing", "applied", "dismissed"}
        if closed:
            _review_text(row["resolved_at"], "resolution time", 80)
            _review_text(row["resolved_by"], "resolver", 200)
        elif row["resolved_at"] is not None or row["resolved_by"] is not None:
            raise ValueError("open candidate cannot have a resolution")
        if attempted:
            _version(row["result_version"])
            _review_text(row["reviewer"], "reviewer", 200)
            _review_text(row["reviewed_at"], "review time", 80)
        elif any(row[field] is not None for field in ("result_version", "reviewer", "reviewed_at")):
            raise ValueError("unpublished candidate cannot have a result")
        return row
    except (ValueError, TypeError, KeyError) as error:
        raise MemoryConflict("candidate integrity check failed") from error


def _all_reviews(fd, project):
    files = [name[:-5] for name in os.listdir(fd) if name.endswith(".json") and _HASH.fullmatch(name[:-5])]
    if len(files) > 512:
        raise MemoryConflict("candidate queue exceeds safe scan limit")
    return [_read_review(fd, project, filename) for filename in files]


def _save_review(fd, row, *, initial=False):
    target = row["digest"] + ".json"
    data = _review_json(row)
    if len(data) > _REVIEW_BYTES:
        raise ValueError("candidate exceeds size limit")
    if initial:
        _publish_new(fd, target, data)
        return
    temp = ".review-" + uuid.uuid4().hex
    _new_file(fd, temp, data)
    try:
        os.replace(temp, target, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=fd)
    os.fsync(fd)


def _close_review(fd, project, row, state, reviewer):
    old = sorted((r for r in _all_reviews(fd, project) if r["status"] in {"applied", "rejected", "dismissed"}),
                 key=lambda r: (r["resolved_at"], r["digest"]), reverse=True)
    # Retention never drops a draft or published Markdown revision. Only closed queue
    # receipts can be pruned; current notes and the independent history stay intact.
    for expired in old[_REVIEW_CLOSED - 1:]:
        os.unlink(expired["digest"] + ".json", dir_fd=fd)
    row.update(status=state, resolved_at=_now(), resolved_by=reviewer)
    _save_review(fd, row)


def _show_review(row, *, detail=True):
    payload = row["payload"]
    note_id = _review_note_id(payload, row["digest"])
    result = {key: value for key, value in payload.items() if key != "body" or detail}
    result.update(id=row["digest"], digest=row["digest"], note_id=note_id, status=row["status"],
                  created_at=row["created_at"], reviewer=row.get("reviewer") or row.get("resolved_by"),
                  result_version=row.get("result_version"), resolved_at=row.get("resolved_at"),
                  resolved_by=row.get("resolved_by"))
    return result


def _maintenance_evidence(task_id, evidence):
    if not isinstance(evidence, (list, tuple)) or not 1 <= len(evidence) <= 8:
        raise ValueError("automatic maintenance requires explicit versioned evidence")
    proof = rf"task:{re.escape(task_id)}:revision:[1-9][0-9]{{0,15}}"
    artifact = r"(?:artifact|verification):[A-Za-z0-9_.:-]{1,120}@[0-9a-f]{64}"
    refs = sorted({_review_text(item, "evidence reference", 240) for item in evidence})
    if (sum(bool(re.fullmatch(proof, ref)) for ref in refs) != 1
            or any(not re.fullmatch(proof, ref) and not re.fullmatch(artifact, ref) for ref in refs)):
        raise ValueError("maintenance evidence needs the verified revision of the same task")
    return refs


def _maintenance_candidate(project, value, evidence, event):
    keys = {"kind", "category", "body", "source", "note_id", "expected_version", "status", "applies_to", "reason"}
    if not isinstance(value, dict) or set(value) - keys:
        raise ValueError("maintenance accepts explicit ordinary notes, not logs, tool actions or policy")
    category = value.get("category")
    if not isinstance(category, str) or category not in _AUTO_CATEGORIES:
        raise ValueError("only ordinary facts, evidence, hypotheses and skill notes may be maintained automatically")
    status = "hypothesis" if category == "hypothesis" else "verified"
    if value.get("status") not in (None, status):
        raise ValueError("maintenance cannot promote, retire or disable a claimed note")
    reason = _review_text(value.get("reason", ""), "reason", 550, blank=True)
    # Namespacing the candidate by event keeps this automation separate from the
    # manually staged queue and ties the history to one approved evidence scope.
    reason = f"{reason} | verified event {event}" if reason else f"verified event {event}"
    payload = _review_payload(project, value.get("kind"), value.get("body"), value.get("source"), evidence,
                              category, value.get("note_id"), value.get("expected_version"), status,
                              value.get("applies_to", ""), reason)
    return dict(payload, inherit_scope=value.get("kind") == "update" and "applies_to" not in value)


def _maintenance_result(status, *, writes=0, results=(), **more):
    return dict(status=status, writes=writes, provider_calls=0, results=list(results), **more)


def _maintenance_load(directory, day):
    try:
        fd = os.open("receipt.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return dict(day=day, entries={})
    with os.fdopen(fd, "rb") as stream:
        found = os.fstat(fd)
        if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1 or found.st_size > _AUTO_RECEIPT_BYTES:
            raise MemoryConflict("invalid maintenance journal")
        data = stream.read(_AUTO_RECEIPT_BYTES + 1)
    try:
        if len(data) > _AUTO_RECEIPT_BYTES:
            raise ValueError
        state = json.loads(data)
        date.fromisoformat(state["day"])
        entries = state["entries"]
        if not isinstance(entries, dict) or len(entries) > _AUTO_CAP * _AUTO_RETENTION_DAYS:
            raise ValueError
        for key, item in entries.items():
            _version(key)
            _version(item["digest"])
            if date.fromisoformat(item["day"]) > date.fromisoformat(state["day"]):
                raise ValueError
            if type(item["reserved"]) is not int or not 1 <= item["reserved"] <= 3:
                raise ValueError
            if (not isinstance(item["results"], list) or len(item["results"]) > item["reserved"]
                    or item["status"] not in {"in_progress", "applied", "partial", "blocked", "no_change"}):
                raise ValueError
            for result in item["results"]:
                _maintenance_check_result(result)
        return state
    except (TypeError, KeyError, ValueError) as error:
        raise MemoryConflict("maintenance journal cannot be verified") from error


def _maintenance_check_result(result):
    reasons = {"protected_or_changed_scope", "stale_base", "candidate_already_reviewed",
               "publication_needs_review", "not_published"}
    if (not isinstance(result, dict) or set(result) - {"status", "reason", "candidate_id", "note_id", "version"}
            or result["status"] not in {"applied", "unchanged", "blocked", "uncertain"}):
        raise ValueError("malformed maintenance result")
    if "reason" in result and result["reason"] not in reasons:
        raise ValueError("unknown maintenance result reason")
    if result.get("candidate_id") is not None:
        _version(result["candidate_id"])
    if "note_id" in result:
        _id(result["note_id"])
    if "version" in result:
        _version(result["version"])


def _maintenance_save(directory, value):
    temp = ".receipt-" + uuid.uuid4().hex
    data = _review_json(value)
    if len(data) > _AUTO_RECEIPT_BYTES:
        raise ValueError("maintenance journal exceeds its retention budget")
    _new_file(directory, temp, data)
    try:
        os.replace(temp, "receipt.json", src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=directory)
    os.fsync(directory)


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
    route only create/update/rollback. Proposal actions require the same project and
    human review for apply/reject. A conflict is not permission to retry blindly.
    """
    if not isinstance(data, dict):
        raise ValueError("memory request must be an object")
    if any(k in data for k in ("vault", "vault_path", "path", "directory")):
        raise ValueError("memory requests cannot set a filesystem location")
    _project(project_id)
    service = VaultMemory(vault_path)
    if action == "list":
        return {"notes": service.list(project_id, query=data.get("q", ""))}
    if action == "candidate-list":
        return {"candidates": service.list_candidates(project_id)}
    if action == "candidate-read":
        return {"candidate": service.read_candidate(project_id, data.get("candidate_id"))}
    if action == "candidate-stage":
        candidate = service.stage_candidate(
            project_id, kind=data.get("kind"), category=data.get("category"), body=data.get("body"),
            source=_source(data), evidence=data.get("evidence"), note_id=data.get("note_id"),
            expected_version=data.get("expected_version"), status=data.get("status"), applies_to=data.get("applies_to"),
            reason=data.get("reason", ""),
        )
        return {"candidate": candidate}
    if action == "candidate-apply":
        return service.apply_candidate(project_id, data.get("candidate_id"),
                                       expected_digest=data.get("expected_digest"), reviewer=data.get("reviewer"))
    if action == "candidate-reject":
        return {"candidate": service.reject_candidate(project_id, data.get("candidate_id"),
                                                       expected_digest=data.get("expected_digest"),
                                                       reviewer=data.get("reviewer"))}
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
