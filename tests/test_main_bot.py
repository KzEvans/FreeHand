"""The main conversation is durable and project contexts never leak into it."""
import pytest

from freehand.hybrid.service import MAIN_BOT_THREAD, Service


def test_main_bot_has_its_own_durable_conversation_and_catalogs(tmp_path):
    data = tmp_path / "workspace.sqlite3"
    service = Service(tmp_path, data)
    a = service.post("projects", {"name": "Alpha"})["project"]["id"]
    assert service.get("main-chat", {}) == {"messages": [], "has_more": False}
    service.post("chat", {"project_id": a, "text": "Private project discussion",
                          "request_id": "aaaaaaaaaaaaaaaa"})
    response = service.post("main-chat", {"text": "Hello, main Bot", "request_id": "bbbbbbbbbbbbbbbb"})
    assert response["task"]["project_id"] == MAIN_BOT_THREAD
    service.post("tasks", {"project_id": a, "title": "Visible task"})
    service.post("roles", {"project_id": a, "name": "Worker"})
    service.close()

    service = Service(tmp_path, data)
    try:
        assert [m["text"] for m in service.get("main-chat", {})["messages"]] == ["Hello, main Bot"]
        assert [m["text"] for m in service.get("chat", {"project_id": a})["messages"]] == [
            "Private project discussion",
        ]
        assert [x["id"] for x in service.get("projects", {})["projects"]] == [a]
        assert [x["title"] for x in service.get("task-overview", {})["items"]] == ["Visible task"]
        assert [x["name"] for x in service.get("member-index", {})["items"]] == ["Worker"]
        assert service.get("library-index", {})["items"] == []
        with pytest.raises(ValueError):
            service.post("main-chat", {"project_id": a, "text": "Must refuse"})
        with pytest.raises(ValueError):
            service.get("board", {"project_id": MAIN_BOT_THREAD})
    finally:
        service.close()


def test_local_policy_file_can_be_added_after_desktop_starts(tmp_path):
    service = Service(tmp_path, tmp_path / "workspace.sqlite3")
    try:
        assert service.get("capabilities", {})["runtimes"][0]["status"] == "unverified"
        policy = tmp_path / "settings.json"
        policy.write_text('{"runtimes":{"claude":{"verified_subscription":true,"verified_no_overage":true}}}')
        assert service.get("capabilities", {})["runtimes"][0]["status"] == "configured"
        policy.unlink()
        assert service.get("capabilities", {})["runtimes"][0]["status"] == "unverified"
    finally:
        service.close()
