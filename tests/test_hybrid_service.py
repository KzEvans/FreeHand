import json
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from freehand import server
from freehand.hybrid.service import Service


def online(service, task, *, timeout=5):
    end = time.monotonic() + timeout
    while service.busy() and time.monotonic() < end:
        time.sleep(.01)
    assert not service.busy()
    return service.get("board", {"project_id": task["project_id"]})


def create(service):
    project = service.post("projects", {"name": "Fixture"})["project"]
    task = service.post("tasks", {"project_id": project["id"], "title": "Check a fixture"})["task"]
    return project, task


def test_no_model_for_board_and_unverified_run_waits(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: launched.append(a))
    run_dir = tmp_path / "root"
    run_dir.mkdir()
    service = Service(run_dir, tmp_path / "db" / "state.sqlite")
    project, task = create(service)
    assert service.get("board", {"project_id": project["id"]})["tasks"][0]["status"] == "queued"
    response = service.post("run", {"task_id": task["id"]})
    assert response["status"] == "quota_limited"
    assert service.get("board", {"project_id": project["id"]})["attempts"] == []
    with pytest.raises(ValueError, match="Fast"):
        service.post("run", {"task_id": task["id"], "fast": True})
    with pytest.raises(ValueError, match="Workspace"):
        service.post("run", {"task_id": task["id"], "workspace": ".."})
    assert launched == []


def test_fixture_run_does_not_claim_acceptance(tmp_path, monkeypatch):
    now = time.time()
    fs = tmp_path / "local.json"
    fs.write_text(json.dumps({"runtimes": {"native": {
        "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
        "quota_pool": "default", "quota_unit": "requests", "model": "fixture-native", "models": ["fixture-native"],
        "observations": [{"window": "default", "remaining": 2, "observed_at": now - 1, "valid_until": now + 60,
                          "source": "test-fixture"}]
    }}}))

    def fixture(prompt, **kwargs):
        assert prompt == "Check a fixture"
        assert kwargs["model"] == "fixture-native"
        yield {"kind": "started"}
        yield {"kind": "session", "session_id": "mock-native-session"}
        yield {"kind": "usage", "usage": {"input_tokens": 10, "output_tokens": 2}, "cumulative": True}
        yield {"kind": "completed", "text": "Fixture output"}

    monkeypatch.setattr("freehand.hybrid.service._native_stream", fixture)
    service = Service(tmp_path, tmp_path / "db" / "state.sqlite", fs)
    _, task = create(service)
    result = service.post("run", {"task_id": task["id"], "runtime": "native"})
    assert result["status"] == "running"
    board = online(service, task)
    assert board["tasks"][0]["status"] == "partial"
    assert board["attempts"][0]["session_id"] == "mock-native-session"
    assert service.get("usage", {"project_id": task["project_id"]})["usage"]
    service.post("verify", {"task_id": task["id"], "evidence": "Checked offline fixture", "revision": 1})
    assert service.get("board", {"project_id": task["project_id"]})["tasks"][0]["status"] == "verified"


def test_hybrid_http_guard_and_opt_in(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    web, _ = server.make_server(tmp_path)
    try:
        assert web.RequestHandlerClass.hub.hybrid is None
    finally:
        web.server_close()

    web, hub = server.make_server(tmp_path, hybrid=True)
    thread = threading.Thread(target=web.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{web.server_port}"
        assert "/hybrid.html?" in server.address(web, hub, standalone_hybrid=True)
        with pytest.raises(HTTPError) as error:
            urlopen(base + "/api/hybrid/projects", timeout=3)
        assert error.value.code == 403
        get = Request(base + "/api/hybrid/projects", headers={"Authorization": "Bearer " + hub.token})
        with urlopen(get, timeout=3) as response:
            assert json.load(response) == {"projects": []}
        wrong_origin = Request(base + "/api/hybrid/projects", data=b'{"name":"not authorised"}',
                               headers={"Authorization": "Bearer " + hub.token, "Content-Type": "application/json",
                                        "Origin": "https://example.org"})
        with pytest.raises(HTTPError) as error:
            urlopen(wrong_origin, timeout=3)
        assert error.value.code == 403
    finally:
        web.shutdown()
        web.server_close()
        thread.join(timeout=3)


def test_bot_message_replay_preserves_one_task_and_one_message(tmp_path):
    service = Service(tmp_path, tmp_path / "db" / "state.sqlite")
    project = service.post("projects", {"name": "Example"})["project"]
    payload = {"project_id": project["id"], "text": "Keep this task",
               "request_id": "0123456789abcdef0123456789abcdef"}
    first = service.post("bot", payload)
    second = service.post("bot", payload)
    assert first["task"]["id"] == second["task"]["id"]
    board = service.get("board", {"project_id": project["id"]})
    assert len(board["tasks"]) == 1
    assert sum(event["kind"] == "user" for event in board["timeline"]) == 1


def test_auto_waits_if_observation_has_no_quality_evidence(tmp_path):
    now = time.time()
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"runtimes": {"native": {
        "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
        "quota_pool": "default", "quota_unit": "requests", "model": "fixture-native", "models": ["fixture-native"],
        "observations": [{"window": "default", "remaining": 99, "observed_at": now - 1, "valid_until": now + 60,
                          "source": "fixture"}]
    }}}))
    service = Service(tmp_path, tmp_path / "db" / "state.sqlite", path)
    _, task = create(service)
    response = service.post("run", {"task_id": task["id"], "runtime": "auto"})
    assert response["status"] == "quota_limited"
    assert "quality" in response["reason"]
