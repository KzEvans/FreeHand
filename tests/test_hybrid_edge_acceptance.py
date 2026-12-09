"""Synthetic directories and local operator attestations only: no real Edge or extension installation."""

import json
import os
import time
from pathlib import Path

import pytest

from freehand.hybrid.tools_bridge import Scope, ToolBlocked, ToolBridge, edge_store_url, main


EXTENSION = "abcdefghijklmnopabcdefghijklmnop"
OTHER = "p" * 32
STORE = f"https://microsoftedge.microsoft.com/addons/detail/{EXTENSION}/"
LISTING = f"https://microsoftedge.microsoft.com/addons/detail/demo-addon/{EXTENSION}?hl=zh-CN&gl=tw#details"
ALIAS = "edge-acceptance"

pytestmark = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd, reason="safe local directory access required")


@pytest.fixture
def target(tmp_path):
    path = tmp_path / "dedicated" / "Profile 2"
    path.mkdir(parents=True)
    database = tmp_path / "tools.sqlite"
    bridge = ToolBridge(database, edge_profiles={ALIAS: path})
    try:
        yield bridge, database, path
    finally:
        bridge.close()


def _proof(path, state="absent", *, evidence="ops.edge.before", when=None, feature="not_run"):
    return {"observed_profile": path, "observed_extension_id": EXTENSION, "observed_state": state,
            "evidence": evidence, "observed_at": time.time() if when is None else when, "feature_check": feature}


def test_official_store_url_only_drops_tracking_and_binds_exact_id():
    assert edge_store_url(LISTING, EXTENSION) == edge_store_url(STORE, EXTENSION) == STORE
    for invalid in [
        STORE.replace("https:", "http:"),
        STORE.replace("microsoftedge.microsoft.com", "microsoftedge.microsoft.com.example.org"),
        STORE.replace("microsoftedge.microsoft.com", "microsoftedge.microsoft.com@invalid.example"),
        STORE.replace("microsoftedge.microsoft.com", "invalid.example@microsoftedge.microsoft.com"),
        STORE.replace("microsoft.com", "microsoft.com:443"),
        STORE.replace("microsoft.com", "microsoft.com."),
        STORE.replace(EXTENSION, OTHER),
        STORE.replace(EXTENSION, "%2e%2e/" + EXTENSION),
        STORE.replace("detail/", "detail/%2f"),
        STORE.replace("/addons", "\\addons"),
        STORE + "extension.crx",
        "\n" + STORE,
        "edge://extensions",
        "file:///tmp/addon.crx",
    ]:
        with pytest.raises(ToolBlocked):
            edge_store_url(invalid, EXTENSION)
    with pytest.raises(ToolBlocked):
        edge_store_url(STORE, "q" * 32)


def test_passive_footprint_only_visits_target_directories(target, monkeypatch):
    bridge, _, profile = target
    extension = profile / "Extensions" / EXTENSION
    extension.mkdir(parents=True)
    (profile / "Extensions" / OTHER).symlink_to("/dev/null", target_is_directory=True)
    for file in ("Preferences", "Secure Preferences", "History", "Cookies"):
        (profile / file).write_text("unrelated and private", encoding="utf-8")

    def fail(*_args, **_kwargs):
        raise AssertionError("Edge status must not read contents, enumerate, spawn or use network")

    from freehand.hybrid import tools_bridge

    original = tools_bridge._edge_directory
    visited = []

    def trace(path, **kwargs):
        visited.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(tools_bridge, "_edge_directory", trace)
    monkeypatch.setattr(Path, "read_bytes", fail)
    monkeypatch.setattr(Path, "read_text", fail)
    monkeypatch.setattr(os, "scandir", fail)
    monkeypatch.setattr(os, "listdir", fail)
    monkeypatch.setattr("subprocess.Popen", fail)
    result = bridge.edge_status(ALIAS, EXTENSION)
    assert visited == [profile, "Extensions", EXTENSION]
    assert result["file_footprint"] == "present"
    assert result["status"] == "needs_browser_observation"
    assert result["details_url"] == f"edge://extensions/?id={EXTENSION}"
    assert str(profile) not in json.dumps(result)


def test_footprint_is_fail_closed_for_wrong_or_replaced_profile(target, tmp_path):
    bridge, db, profile = target
    with pytest.raises(ToolBlocked, match="pin a dedicated"):
        bridge.edge_status(str(profile), EXTENSION)
    with pytest.raises(ToolBlocked, match="multiple aliases"):
        ToolBridge(db, edge_profiles={ALIAS: profile, "duplicate": profile})
    outside = tmp_path / "unrelated"
    outside.mkdir()
    (outside / EXTENSION).mkdir()
    (profile / "Extensions").symlink_to(outside, target_is_directory=True)
    assert bridge.edge_status(ALIAS, EXTENSION)["file_footprint"] == "unknown"
    review = bridge.edge_review("t", "a", ALIAS, EXTENSION, STORE)
    with pytest.raises(ToolBlocked, match="footprint"):
        bridge.edge_handoff("op", review, approval_digest=review["digest"], **_proof(profile))
    profile.rename(profile.with_name("moved"))
    profile.mkdir()
    with pytest.raises(ToolBlocked, match="identity changed"):
        bridge.edge_status(ALIAS, EXTENSION)


def test_handoff_requires_matching_fresh_review_and_holds_only_local_bridge(target, monkeypatch):
    bridge, database, profile = target
    now = time.time()
    review = bridge.edge_review("task-1", "attempt-1", ALIAS, EXTENSION, LISTING)
    assert review["file_footprint"] == "not_observed"

    def fail(*_args, **_kwargs):
        raise AssertionError("a handoff must not launch Edge, a Cua/Ego driver, or open the store")

    monkeypatch.setattr("subprocess.Popen", fail)
    monkeypatch.setattr("webbrowser.open", fail)
    before = _proof(profile, when=now)
    with pytest.raises(ToolBlocked, match="separately approve"):
        bridge.edge_handoff("op-1", review, **before)
    with pytest.raises(ToolBlocked, match="separately approve"):
        bridge.edge_handoff("op-1", review, approval_digest="1" * 64, **before)
    for patch, phrase in [
        ({"observed_profile": profile.parent}, "Profile Path"),
        ({"observed_extension_id": OTHER}, "does not match"),
        ({"observed_state": "unknown"}, "unknown is not evidence"),
        ({"observed_at": now - 200}, "fresh observation"),
    ]:
        with pytest.raises(ToolBlocked, match=phrase):
            bridge.edge_handoff("op-1", review, approval_digest=review["digest"], **(before | patch))
    with pytest.raises(ToolBlocked, match="changed"):
        bridge.edge_handoff("op-1", review | {"attempt_id": "different"}, approval_digest=review["digest"], **before)

    scope = Scope("local", profile="browser-profile", space="task", page="p1")
    lease = bridge.acquire("in-flight", scope)
    with pytest.raises(ToolBlocked, match="release ongoing"):
        bridge.edge_handoff("op-1", review, approval_digest=review["digest"], **before)
    bridge.release(lease)
    pending = bridge.edge_handoff("op-1", review, approval_digest=review["digest"], **before)
    assert pending["state"] == "manual_unverified" and pending["store_url"] == STORE
    assert not pending["automatic_dispatch"]

    reopened = ToolBridge(database, edge_profiles={ALIAS: profile})
    try:
        with pytest.raises(ToolBlocked, match="manual control"):
            reopened.acquire("independent-local", Scope("local", display="primary"))
        known = reopened.edge_inspect("op-1")
        replay = reopened.edge_handoff("op-1", review, approval_digest=review["digest"], **before)
        assert replay["state"] == known["state"] == "manual_unverified" and replay["replay"]
        assert "store_url" not in known and "store_url" not in replay
        with pytest.raises(ToolBlocked, match="reused"):
            reopened.edge_handoff("op-1", review, approval_digest=review["digest"],
                                  **(before | {"evidence": "mismatched"}))
        with pytest.raises(ToolBlocked, match="already waiting"):
            reopened.edge_handoff("op-another", review, approval_digest=review["digest"], **before)
    finally:
        reopened.close()
    data = database.read_bytes()
    assert os.fsencode(profile) not in data and b"gl=tw" not in data


def test_accept_requires_new_same_target_evidence_and_functional_check(target, monkeypatch):
    bridge, _, profile = target
    now = time.time()
    monkeypatch.setattr("freehand.hybrid.tools_bridge.time.time", lambda: now)
    review = bridge.edge_review("t", "a", ALIAS, EXTENSION, STORE)
    before = _proof(profile)
    bridge.edge_handoff("op", review, approval_digest=review["digest"], **before)
    now += 1
    with pytest.raises(ToolBlocked, match="new, post-handoff"):
        bridge.edge_accept("op", **_proof(profile))
    with pytest.raises(ToolBlocked, match="fresh observation"):
        bridge.edge_accept("op", **_proof(profile, "enabled", evidence="after", feature="passed", when=now - 2))
    with pytest.raises(ToolBlocked, match="unknown is not evidence"):
        bridge.edge_accept("op", **_proof(profile, "unknown", evidence="after"))
    assert bridge.edge_inspect("op")["state"] == "manual_unverified"
    (profile / "Extensions" / EXTENSION).mkdir(parents=True)
    with pytest.raises(ToolBlocked, match="footprint"):
        bridge.edge_accept("op", **_proof(profile, "absent", evidence="after"))

    after = _proof(profile, "enabled", evidence="after", feature="passed")
    assert bridge.edge_accept("op", **after)["state"] == "accepted"
    assert bridge.edge_accept("op", **after)["replay"]
    multiple = bridge.edge_handoff("op", review, approval_digest=review["digest"], **before)
    assert multiple["state"] == "accepted" and "store_url" not in multiple
    assert bridge.acquire("released", Scope("local", display="primary"))
    with pytest.raises(ToolBlocked, match="already resolved"):
        bridge.edge_accept("op", **(after | {"evidence": "another"}))
    new = bridge.edge_review("t", "a", ALIAS, EXTENSION, STORE)
    with pytest.raises(ToolBlocked, match="result exists"):
        bridge.edge_handoff("op-other", new, **after)


@pytest.mark.parametrize("observed,feature,outcome", [
    ("disabled", "not_run", "installed_disabled"),
    ("enabled", "not_run", "installed_feature_unverified"),
    ("enabled", "failed", "installed_feature_unverified"),
    ("enabled", "passed", "accepted"),
])
def test_already_present_never_reissues_install(target, observed, feature, outcome):
    bridge, _, profile = target
    (profile / "Extensions" / EXTENSION).mkdir(parents=True)
    review = bridge.edge_review("t", "a", ALIAS, EXTENSION, STORE)
    with pytest.raises(ToolBlocked, match="do not reinstall"):
        bridge.edge_handoff("not-installed", review, approval_digest=review["digest"], **_proof(profile))
    result = bridge.edge_handoff("op", review, **_proof(profile, observed, feature=feature))
    assert result["state"] == outcome and "store_url" not in result
    assert result["observation"]["source"] == "local_operator"


def test_operator_cli_recovers_without_approval_or_browser_launch(target, capsys):
    _, database, profile = target
    argv = ["--db", str(database), "--edge-profile", f"{ALIAS}={profile}"]
    assert main(argv + ["edge-status", ALIAS, EXTENSION]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "needs_browser_observation"
    assert main(argv + ["edge-review", "t", "a", ALIAS, EXTENSION, LISTING]) == 0
    raw_review = capsys.readouterr().out
    review = json.loads(raw_review)
    now = time.time()
    flags = ["--observed-profile", str(profile), "--observed-extension-id", EXTENSION, "--observed-state", "absent"]
    pre = flags + ["--observed-at", str(now), "--evidence", "pre"]
    assert main(argv + ["edge-handoff", "op", raw_review, "--approval-digest", review["digest"]] + pre) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "manual_unverified"
    assert main(["--db", str(database), "edge-inspect", "op"]) == 0
    assert "store_url" not in json.loads(capsys.readouterr().out)
    assert main(argv + ["edge-accept", "op"] + flags + ["--observed-at", str(time.time()), "--evidence", "post"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "not_installed"
