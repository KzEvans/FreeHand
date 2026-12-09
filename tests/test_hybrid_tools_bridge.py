import json
import os
import threading
import time

import pytest

from freehand.hybrid.tools_bridge import Scope, ToolBlocked, ToolBridge, tool_catalog, tool_help


DESK = Scope("local", display="primary", pid=123, window_id=456)
PAGE = Scope("local", profile="Work", space="paper", page="p1")


@pytest.fixture
def tools(tmp_path):
    # A standalone, harmless fixture driver. No network, global browser config, or vendor binary.
    path = tmp_path / "offline-driver"
    path.write_text(
        "#!/usr/bin/env python3\nimport json, sys\n"
        "data = sys.stdin.read()\n"
        "print(json.dumps({'args': sys.argv[1:], 'request': data}))\n", encoding="utf-8")
    path.chmod(0o700)
    return {"cua": str(path), "ego": str(path)}


def test_discovery_is_passive_and_explicit_enable_required(tmp_path, monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("no probe or model call")

    monkeypatch.setattr("subprocess.Popen", fail)
    b = ToolBridge(tmp_path / "state")
    assert {r["driver"] for r in b.status()} == {"cua", "ego"}
    assert not any(r["enabled"] for r in b.status())
    assert [r["name"] for r in tool_catalog("agent-owned")] == ["ego.snapshot"]
    assert tool_help("cua.click")["mutating"]
    with pytest.raises(ToolBlocked):
        tool_help("cua.run")
    with pytest.raises(ToolBlocked):
        b.dispatch(b.acquire("task-a", DESK), "id", "cua.status")
    with pytest.raises(ToolBlocked):
        ToolBridge(tmp_path / "elsewhere", binaries={"ego": "not-a-pinned-path"})
    b.close()


def test_resource_domains_across_connections_and_profile_wide_fence(tmp_path):
    first, second = (ToolBridge(tmp_path / "store") for _ in range(2))
    a = first.acquire("t1", PAGE)
    with pytest.raises(ToolBlocked):
        second.acquire("t2", PAGE)
    # Same profile shares cookies, but distinct pages have separate mutation leases.
    b = second.acquire("t2", Scope("local", profile="Work", space="paper", page="p2"))
    c = second.acquire("t3", Scope("local", profile="Work", space="code", page="p1"))
    d = second.acquire("t4", Scope("local", profile="Other", space="code", page="p1"))
    with pytest.raises(ToolBlocked):
        first.acquire("t5", Scope("local", profile="Work"))
    with pytest.raises(ToolBlocked):
        first.acquire("t5", DESK)
    for token in (a, b, c):
        first.release(token)
    profile_lease = first.acquire("account-check", Scope("local", profile="Work"))
    with pytest.raises(ToolBlocked):
        first.acquire("t1", PAGE)
    second.release(profile_lease)
    second.release(d)
    desk = first.acquire("screens", DESK)
    with pytest.raises(ToolBlocked):
        second.acquire("collision", Scope("local", display="another-display"))
    first.release(desk)
    with pytest.raises(ToolBlocked):
        second.acquire("t", Scope("remote", display="primary"))
    first.close()
    second.close()


def test_cua_window_click_journal_and_reconciliation(tmp_path, tools):
    db = tmp_path / "store"
    b = ToolBridge(db, binaries=tools)
    token = b.acquire("attempt-1", DESK)
    p = {"observation": "snap", "x": 15, "y": 11}
    with pytest.raises(ToolBlocked, match="snapshot"):
        b.dispatch(token, "click", "cua.click", p)
    observation = b.dispatch(token, "snap", "cua.window")
    frame = json.loads(observation["output"])
    assert frame["args"] == ["call", "get_window_state"]
    assert json.loads(frame["request"])["window_id"] == 456
    click = b.dispatch(token, "click", "cua.click", p)
    assert click["state"] == "sent_unverified"
    assert json.loads(json.loads(click["output"])["request"])["delivery_mode"] == "background"
    b.close()
    b = ToolBridge(db, binaries=tools)
    assert b.dispatch(token, "click", "cua.click", p) == {
        "id": "click", "replay": True, "state": "sent_unverified"}
    with pytest.raises(ToolBlocked, match="reused"):
        b.dispatch(token, "click", "cua.click", {**p, "x": 100})
    assert b.dispatch(token, "new-snap", "cua.window")["state"] == "observed"
    with pytest.raises(ToolBlocked, match="uncertain effects"):
        b.dispatch(token, "changed-action", "cua.click", {**p, "observation": "new-snap"})
    b.reconcile("click", "applied", "task-1/new-snap")
    assert b.dispatch(token, "click", "cua.click", p)["state"] == "applied"
    with pytest.raises(ToolBlocked):
        b.reconcile("click", "not_applied", "another finding")
    b.close()


def test_ego_operations_are_fixed_programs_with_verified_identity(tmp_path, tools):
    b = ToolBridge(tmp_path / "state", binaries=tools)
    token = b.acquire("t", PAGE)
    answer = b.dispatch(token, "obs", "ego.snapshot")
    code = json.loads(answer["output"])
    assert code["args"] == ["nodejs"]
    assert "rows[0].ownership !== 'agent'" in code["request"]
    assert "rows[0].profileId !== c.profile" in code["request"]
    assert "useTaskSpace(rows[0].id)" in code["request"]
    for name, data in [
        ("ego.evaluate", {"js": "alert(1)"}),
        ("ego.click", {"observation": "obs", "ref": "css=*"}),
        ("ego.navigate", {"url": "javascript:void(0)"}),
        ("ego.navigate", {"url": "https://name:password@example.com"}),
        ("ego.navigate", {"url": "https://example.org", "raw_args": ["--trace"]}),
        ("ego.create_space", {}),
        ("cua.status", {}),
    ]:
        with pytest.raises(ToolBlocked):
            b.dispatch(token, "bad", name, data)
    url = 'https://example.com/?x=");throw+Error("'
    res = b.dispatch(token, "nav", "ego.navigate", {"url": url})
    assert res["state"] == "sent_unverified"
    code = json.loads(res["output"])["request"]
    assert f"await p.goto({json.dumps(url)});" in code
    assert "confirm" not in res["state"]
    assert "password" not in (tmp_path / "state").read_bytes().decode("latin1")
    b.close()


def test_handoff_fences_and_demands_new_observation(tmp_path, tools):
    a, b = (ToolBridge(tmp_path / "state", binaries=tools) for _ in range(2))
    token = a.acquire("t1", PAGE)
    a.dispatch(token, "snap", "ego.snapshot")
    b.takeover(Scope("local", profile="Work"))
    with pytest.raises(ToolBlocked, match="revoked"):
        a.dispatch(token, "old", "ego.click", {"ref": "@21", "observation": "snap"})
    with pytest.raises(ToolBlocked):
        a.acquire("t2", PAGE)
    with pytest.raises(ToolBlocked):
        b.resume(Scope("local", profile="Work"), observation=" ")
    b.resume(Scope("local", profile="Work"), observation="operator checked current Profile and Page")
    token2 = a.acquire("t2", PAGE)
    assert token != token2
    with pytest.raises(ToolBlocked, match="snapshot"):
        a.dispatch(token2, "old", "ego.click", {"ref": "@21", "observation": "snap"})
    a.close()
    b.close()


def test_takeover_while_local_command_in_flight(tmp_path):
    binary = tmp_path / "fixture"
    marker = tmp_path / "started"
    binary.write_text(
        "#!/usr/bin/env python3\nimport time\nfrom pathlib import Path\n"
        f"Path({str(marker)!r}).touch()\ntime.sleep(5)\n", encoding="utf-8")
    binary.chmod(0o700)
    a = ToolBridge(tmp_path / "state", binaries={"ego": str(binary)})
    other = ToolBridge(tmp_path / "state")
    token = a.acquire("a", PAGE)
    result = {}
    t = threading.Thread(target=lambda: result.update(a.dispatch(token, "navigate", "ego.navigate",
                                                                 {"url": "https://example.com"})))
    t.start()
    for _ in range(200):
        if marker.exists():
            break
        time.sleep(0.015)
    assert marker.exists()
    other.takeover(PAGE)
    t.join(timeout=2)
    assert not t.is_alive() and result["state"] == "unknown"
    assert result["reason"] == "takeover_or_release"
    other.resume(PAGE, observation="desktop user rechecked tab")
    token2 = a.acquire("b", PAGE)
    with pytest.raises(ToolBlocked, match="uncertain"):
        a.dispatch(token2, "next", "ego.navigate", {"url": "https://example.org"})
    other.reconcile("navigate", "not_applied", "verified current URL")
    a.close()
    other.close()


def test_bounded_preview_artifact_and_no_checkout(tmp_path):
    binary = tmp_path / "fixture"
    binary.write_text("#!/usr/bin/env python3\nprint('A' * 70000)\n", encoding="utf-8")
    binary.chmod(0o700)
    b = ToolBridge(tmp_path / "state", binaries={"cua": str(binary)}, artifacts_root=tmp_path)
    token = b.acquire("task", DESK)
    result = b.dispatch(token, "observe", "cua.window")
    assert result["truncated"] and len(result["output"]) == 65536
    assert os.path.getsize(result["artifact"]["path"]) == result["bytes"] == 70001
    assert result["artifact"]["lease"] == token
    assert b.dispatch(token, "observe", "cua.window")["replay"]
    b.close()


def test_operator_cli_no_driver_or_real_account(tmp_path, capsys, tools):
    from freehand.hybrid.tools_bridge import main

    assert main(["catalog", "Ego"]) == 0
    assert json.loads(capsys.readouterr().out)
    argv = ["--db", str(tmp_path / "state"), "--cua", tools["cua"]]
    assert main(argv + ["acquire", "A", '{"host":"local","display":"primary"}']) == 0
    token = json.loads(capsys.readouterr().out)["lease"]
    assert main(argv + ["dispatch", token, "a", "cua.status"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "observed"
    assert main(argv + ["inspect", "A"]) == 0
    log = json.loads(capsys.readouterr().out)
    assert len(log) == 1 and log[0]["action"] == "a"
    assert "output" not in log[0] and "request" not in log[0]
    with pytest.raises(SystemExit):
        main(argv + ["dispatch", token, "unsafe", "exec-anything"])


def test_profile_wide_page_lease_serializes_identity_changes_without_losing_page(tmp_path, tools):
    b = ToolBridge(tmp_path / "state", binaries=tools)
    token = b.acquire("desk-review", Scope("local", profile="Work", space="paper", page="p1", profile_wide=True))
    with pytest.raises(ToolBlocked):
        b.acquire("independent", Scope("local", profile="Work", space="other", page="p1"))
    another = b.acquire("separate-profile", Scope("local", profile="Other", space="other", page="p1"))
    assert b.dispatch(token, "observe", "ego.snapshot")["state"] == "observed"
    b.release(another)
    b.release(token)
    b.close()


def test_typed_screenshot_uses_owned_location_and_fails_without_real_png(tmp_path, tools):
    import base64

    binary = tmp_path / "fixture-capture"
    encoded = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII="
    binary.write_text(
        "#!/usr/bin/env python3\nimport sys,base64\nfrom pathlib import Path\n"
        f"Path(sys.argv[-1]).write_bytes(base64.b64decode({encoded!r}))\n",
        encoding="utf-8")
    binary.chmod(0o700)
    b = ToolBridge(tmp_path / "state", binaries={"cua": str(binary), "ego": tools["ego"]}, artifacts_root=tmp_path)
    token = b.acquire("test", DESK)
    result = b.dispatch(token, "image", "cua.screenshot")
    assert result["state"] == "observed" and result["image"]["type"] == "image/png"
    assert result["image"]["bytes"] == len(base64.b64decode(encoded))
    assert b.dispatch(token, "image", "cua.screenshot")["image"] == result["image"]
    b.release(token)
    page = b.acquire("test-browser", PAGE)
    missing = b.dispatch(page, "missing", "ego.screenshot")
    assert missing["state"] == "failed" and missing["reason"] == "missing_image"
    b.close()
    b = ToolBridge(tmp_path / "state", binaries=tools)
    with pytest.raises(ToolBlocked, match="artifact directory"):
        b.dispatch(page, "private", "ego.screenshot")
    b.close()
