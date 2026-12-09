"""Offline provenance and scoped source reuse, with no live backend, model, or desktop account."""
import os

import pytest

from freehand.hybrid import artifacts, context
from freehand.hybrid.local_project import init_local_projects, save_artifact
from freehand.hybrid.state import Store


@pytest.fixture
def ws(tmp_path):
    with Store(tmp_path / "workbench.sqlite") as store:
        init_local_projects(store)
        store.create_project("Research", project_id="p")
        store.create_project("Other research", project_id="q")
        source = tmp_path / "research"
        source.mkdir()
        yield store, source


def register(store, root, relative, value, *, project="p"):
    (root / relative).write_bytes(value)
    task = store.create_task(project, "Provenance receipt")
    return save_artifact(store, task, str(root), {**artifacts.capture(root, relative), "workspace": "."})


def current_run(store, *, tid=None, runtime="claude", session_id="exact", account="account", model="m"):
    if tid is None:
        tid = store.create_task("p", "Research follow-up")["id"]
    return store.start_attempt(tid, runtime, account=account, model=model, session_id=session_id)


def completed_checkpoint(store, text, *, tid=None, refs=None, verify=True, project="p"):
    if tid is None:
        tid = store.create_task(project, "Result")["id"]
    run = store.start_attempt(tid, "native", model="n", account="own")
    result = store.apply_event(run["id"], "once", "finished")
    state = {"output_excerpt": text}
    if refs is not None:
        state["source_references"] = refs
    cp = store.checkpoint(run["id"], state, cursor=result["cursor"])
    if verify:
        store.verify(tid, {"proof": "Offline fixture accepted"})
    return tid, cp


def test_reuse_requires_current_exact_version_and_same_selected_fragment(ws, monkeypatch):
    store, root = ws
    source = register(store, root, "notes.txt", ("abcd台灣與科學\n" * 4).encode())
    ignored = register(store, root, "unselected.txt", b"This is outside the request.")
    calls = []
    original_excerpt, original_recheck = artifacts.excerpt, artifacts.recheck

    def excerpt(*args, **kw):
        calls.append(("excerpt", args[1]))
        return original_excerpt(*args, **kw)

    def recheck(*args, **kw):
        calls.append(("recheck", args[1]))
        return original_recheck(*args, **kw)

    monkeypatch.setattr(artifacts, "excerpt", excerpt)
    monkeypatch.setattr(artifacts, "recheck", recheck)
    cache = context.ExcerptCache(limit=2)
    first_run = current_run(store)
    first = context.artifact_sources(store, "p", [{"id": source["id"], "offset": 4, "limit": 4}],
                                     lambda ref: root, cache=cache, attempt_id=first_run["id"])
    assert first["ready"] and first["entries"][0]["text"] == "台"
    assert first["entries"][0]["next_offset"] == 7
    assert "text" not in first["references"][0]
    store.apply_event(first_run["id"], "end", "finished")
    context.ack_source_reads(store, first_run["id"], first["references"], expected_epoch=0)
    other_run = current_run(store, tid=first_run["task_id"], runtime="native", model="different", session_id="fresh")
    second = context.artifact_sources(store, "p", [{"id": source["id"], "offset": 4, "limit": 4}],
                                      lambda ref: root, cache=cache, attempt_id=other_run["id"])
    assert second["entries"][0]["status"] == "excerpt" and second["entries"][0]["cache_hit"]
    assert second["references"] == first["references"]
    different = context.artifact_sources(store, "p", [{"id": source["id"], "offset": 7, "limit": 4}],
                                         lambda ref: root, cache=cache)
    assert different["entries"][0]["text"] == "灣"
    assert calls == [("excerpt", "notes.txt"), ("recheck", "notes.txt"), ("excerpt", "notes.txt")]
    assert ignored["id"] not in str(first) + str(second) + str(different)
    path = root / "notes.txt"
    stat = path.stat()
    path.write_bytes(path.read_bytes().replace(b"abcd", b"wxyz"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    stale = context.artifact_sources(store, "p", [{"id": source["id"], "offset": 4, "limit": 4}],
                                     lambda ref: root, cache=cache)
    assert not stale["ready"] and stale["entries"][0]["status"] == "changed"
    assert not stale["references"] and "text" not in stale["entries"][0]
    assert calls[-1] == ("recheck", "notes.txt")


def test_credential_files_and_out_of_scope_receipts_never_widen_selection(ws):
    store, root = ws
    foreign = register(store, root, "other.txt", b"Another project", project="q")
    binary = register(store, root, "opaque.bin", b"\x99\x00\xff")
    related = register(store, root, "eligible.txt", b"one short paragraph")
    calls = []

    def resolve(ref):
        calls.append(ref["id"])
        return root

    miss = context.artifact_sources(store, "p", [foreign["id"]], resolve)
    assert miss["entries"][0]["status"] == "unavailable"
    assert calls == [] and not miss["ready"]
    bad = context.artifact_sources(store, "p", [binary["id"]], resolve)
    assert bad["entries"][0]["status"] == "unavailable" and not bad["references"]
    empty = context.artifact_sources(store, "p", [{"id": related["id"], "offset": related["size"]}], resolve)
    assert empty["entries"][0]["status"] == "insufficient" and not empty["references"]
    mismatch = context.artifact_sources(
        store, "p", [{"id": related["id"], "version": foreign["version"]}], resolve,
    )
    assert mismatch["entries"][0]["status"] == "changed" and not mismatch["references"]
    assert calls == [binary["id"], related["id"]]
    wrong_workspace = context.artifact_sources(store, "p", [related["id"]], lambda ref: root.parent)
    assert wrong_workspace["entries"][0]["status"] == "unavailable"
    with pytest.raises(context.SourceError):
        context.artifact_sources(store, "p", [{"id": related["id"], "path": str(root)}], resolve)


def test_retention_inherits_only_exact_confirmed_backend_session_and_known_epoch(ws):
    store, root = ws
    item = register(store, root, "paper.txt", b"A literal selected passage.")
    cache = context.ExcerptCache()
    a = current_run(store)
    prepared = context.artifact_sources(store, "p", [item["id"]], lambda ref: root, attempt_id=a["id"], cache=cache)
    refs = prepared["references"]
    with pytest.raises(context.SourceError):
        context.ack_source_reads(store, a["id"], refs, expected_epoch=0)
    assert store.read_needed(a["id"], item["id"], item["version"])
    store.apply_event(a["id"], "done", "finished")
    with pytest.raises(context.SourceError):
        context.ack_source_reads(store, a["id"], refs, retention="retained", expected_epoch=0, session_id="wrong")
    assert context.ack_source_reads(store, a["id"], refs, retention="retained", expected_epoch=0,
                                    session_id="exact") == 1
    b = current_run(store, tid=a["task_id"])
    inherited = context.artifact_sources(store, "p", [item["id"]], lambda ref: root, attempt_id=b["id"], inherit=True)
    assert inherited["ready"] and inherited["entries"][0]["status"] == "retained"
    assert "text" not in inherited["entries"][0]
    store.invalidate_context(b["id"])
    fresh = context.artifact_sources(store, "p", [item["id"]], lambda ref: root, attempt_id=b["id"], inherit=True)
    assert fresh["entries"][0]["status"] == "excerpt"
    store.apply_event(b["id"], "done", "finished")
    with pytest.raises(context.SourceError):
        context.ack_source_reads(store, b["id"], fresh["references"], retention="retained", expected_epoch=0,
                                 session_id="exact")
    c = current_run(store, tid=a["task_id"])
    again = context.artifact_sources(store, "p", [item["id"]], lambda ref: root, attempt_id=c["id"], inherit=True)
    assert again["entries"][0]["status"] == "excerpt"  # latest matching run was never acknowledged


def test_changed_file_invalidates_retained_content_and_failed_run_does_not_ack(ws):
    store, root = ws
    item = register(store, root, "notes.txt", b"Recorded PDF measurement.")
    a = current_run(store)
    prepared = context.artifact_sources(store, "p", [item["id"]], lambda ref: root, attempt_id=a["id"])
    store.apply_event(a["id"], "end", "finished")
    context.ack_source_reads(store, a["id"], prepared["references"], retention="retained", expected_epoch=0,
                             session_id="exact")
    b = current_run(store, tid=a["task_id"])
    (root / "notes.txt").write_bytes(b"Wrong edition.")
    result = context.artifact_sources(store, "p", [item["id"]], lambda ref: root, attempt_id=b["id"], inherit=True)
    assert not result["ready"] and result["entries"][0]["status"] == "changed"
    store.apply_event(b["id"], "err", "error")
    with pytest.raises(context.SourceError):
        context.ack_source_reads(store, b["id"], prepared["references"])


def test_verified_dependency_uses_only_pinned_current_excerpt(ws, monkeypatch):
    store, root = ws
    old, _ = completed_checkpoint(store, "未驗證引用", verify=False)
    other, _ = completed_checkpoint(store, "Unrelated study", project="q")
    selected, cp = completed_checkpoint(store, "補充證據 223 μm" * 180)
    # Neither raw timeline nor workspace files are a fallback for the handoff.
    monkeypatch.setattr(store, "timeline", lambda *a, **k: pytest.fail("raw history was opened"))
    monkeypatch.setattr(artifacts, "capture", lambda *a, **k: pytest.fail("unselected file was opened"))
    batch = context.dependency_sources(store, "p", [selected, old, other])
    assert not batch["ready"]
    assert [entry["status"] for entry in batch["entries"]] == ["excerpt", "insufficient", "unavailable"]
    row = batch["entries"][0]
    assert row["checkpoint_id"] == cp["id"] and row["task_id"] == selected
    assert len(row["excerpt"].encode("utf-8")) <= 800 and row["has_more"]
    assert "Unrelated study" not in str(batch) and "未驗證引用" not in str(batch)
    assert batch["references"] == context.dependency_sources(store, "p", [selected])["references"]
    assert not context.checkpoint_handoff(store, "p", selected).get("sources_required")
    store.revise(selected, "Clarify the units")
    assert not context.dependency_sources(store, "p", [selected])["ready"]
    assert context.checkpoint_handoff(store, "p", selected) is None


def test_artifact_lineage_requires_new_explicit_matching_preflight(ws):
    store, root = ws
    item = register(store, root, "source.txt", b"Selected trace")
    packet = context.artifact_sources(store, "p", [item["id"]], lambda ref: root)
    first, _ = completed_checkpoint(store, "Verified intermediate result", refs=packet["references"])
    blocked = context.dependency_sources(store, "p", [first])
    assert not blocked["ready"] and blocked["entries"][0]["source_references"] == packet["references"]
    assert context.checkpoint_handoff(store, "p", first)["sources_required"]
    assert "output_excerpt" not in context.checkpoint_handoff(store, "p", first)
    checked = context.dependency_sources(store, "p", [first], verified_refs=packet["references"])
    assert checked["ready"] and checked["entries"][0]["excerpt"] == "Verified intermediate result"
    second, _ = completed_checkpoint(store, "Verified dependent result", refs=checked["references"])
    assert not context.dependency_sources(store, "p", [second])["ready"]
    assert context.dependency_sources(store, "p", [second], verified_refs=packet["references"])["ready"]
    (root / "source.txt").write_bytes(b"Changed version")
    stale = context.artifact_sources(store, "p", [item["id"]], lambda ref: root)
    assert not stale["ready"] and stale["references"] == []
    assert not context.dependency_sources(store, "p", [second], verified_refs=stale["references"])["ready"]
    store.revise(first, "Now a different claim")
    completed_checkpoint(store, "Different accepted claim", tid=first)
    disconnected = context.dependency_sources(store, "p", [second], verified_refs=packet["references"])
    assert not disconnected["ready"] and "checkpoint changed" in disconnected["entries"][0]["reason"]


def test_bad_checkpoint_reference_does_not_expose_other_project_metadata_or_text(ws):
    store, root = ws
    outside = register(store, root, "elsewhere.txt", b"Another project", project="q")
    chosen = context.artifact_sources(store, "q", [outside["id"]], lambda ref: root)
    task, _ = completed_checkpoint(store, "Not valid to forward", refs=chosen["references"])
    batch = context.dependency_sources(store, "p", [task])
    assert not batch["ready"] and batch["entries"][0]["status"] == "insufficient"
    assert "Not valid to forward" not in str(batch) and outside["id"] not in str(batch)
    checkpoint = context.checkpoint_handoff(store, "p", task)
    assert checkpoint["sources_required"] and not checkpoint["source_references"]
    with pytest.raises(context.SourceError):
        context.dependency_sources(store, "p", [task], verified_refs=chosen["references"])


def test_same_printed_session_id_on_different_account_is_not_retention(ws):
    store, root = ws
    item = register(store, root, "notes.txt", b"Same selected bytes")
    cache = context.ExcerptCache()
    a = current_run(store, account="A")
    page = context.artifact_sources(store, "p", [item["id"]], lambda ref: root, cache=cache, attempt_id=a["id"])
    store.apply_event(a["id"], "end", "finished")
    context.ack_source_reads(store, a["id"], page["references"], retention="retained", expected_epoch=0,
                             session_id="exact")
    b = current_run(store, tid=a["task_id"], account="B")
    different = context.artifact_sources(store, "p", [item["id"]], lambda ref: root, cache=cache, attempt_id=b["id"],
                                         inherit=True)
    assert different["ready"] and different["entries"][0]["status"] == "excerpt"
    assert different["entries"][0]["cache_hit"]  # Local bytes reusable; session state and provider cache are not.
