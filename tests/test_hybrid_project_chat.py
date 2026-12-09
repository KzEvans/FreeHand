import json
import time

import pytest

from freehand.hybrid.planner import chat_history
from freehand.hybrid.service import Service
from freehand.hybrid.state import Store
from test_hybrid_orchestration import board, make_workbench


def test_chat_is_scoped_and_retains_only_completed_turns_in_model_input(tmp_path, monkeypatch):
    app, a, _ = make_workbench(tmp_path, monkeypatch, [])
    b = app.post("projects", {"name": "Another project"})["project"]["id"]
    calls = []

    def text(runtime, prompt, **options):
        assert runtime == "claude" and options["proposal_only"] and not options["fast"]
        parsed = json.loads(prompt.split("\n")[-1])
        calls.append(parsed)
        yield {"kind": "started"}
        yield {"kind": "completed", "text": "Response: " + parsed["current_user_request"]}

    monkeypatch.setattr("freehand.hybrid.runtime.run_external", text)
    for project, message in [(a, "First topic"), (b, "Different project only"), (a, "Second question")]:
        payload = {"project_id": project, "text": message}
        if message == "First topic":
            payload["request_id"] = "8e57404f8fa9452a9d15357f9cb05ebf"
        assert app.post("chat", payload)["status"] == "running"
        assert board(app, project)["tasks"] == []
        if "request_id" in payload:
            assert app.post("chat", payload)["replayed"]
    assert calls[2]["project_chat_history"] == [
        {"role": "user", "text": "First topic"},
        {"role": "assistant", "text": "Response: First topic"},
    ]
    displayed = app.get("chat", {"project_id": a})
    assert [x["role"] for x in displayed["messages"]] == ["user", "assistant"] * 2
    assert "Different project only" not in str(displayed)
    older = app.get("chat", {"project_id": a, "before": displayed["messages"][2]["cursor"]})
    assert len(older["messages"]) == 2
    assert len(calls) == 3  # Neither timeline read nor repeated submission calls the model.


def test_missing_quota_is_visible_and_does_not_fallback(tmp_path, monkeypatch):
    app = Service(tmp_path, tmp_path / "db/state.sqlite")
    a = app.post("projects", {"name": "Project"})["project"]["id"]
    monkeypatch.setattr("subprocess.Popen", lambda *_a, **_k: pytest.fail("Unverified use attempted"))
    chat = app.post("chat", {"project_id": a, "text": "Wait for verified quota"})
    assert chat["status"] == "quota_limited"
    assert app.get("chat", {"project_id": a})["messages"][0]["status"] == "quota_limited"
    assert app.post("chat-retry", {"task_id": chat["task"]["id"]})["status"] == "quota_limited"
    assert len(app.get("chat", {"project_id": a})["messages"]) == 1


def test_chat_timeline_cursor_uses_an_exact_boundary(tmp_path):
    with Store(tmp_path / "db.sqlite3") as store:
        a = store.create_project("A")["id"]
        for i in range(55):
            t = store.create_task(a, "Question", task_id=f"chat-{i:02d}")
            store.post_message(a, "user", str(i), task_id=t["id"])
        recent = chat_history(store, a)
        assert recent["has_more"]
        assert [m["text"] for m in recent["messages"]] == [str(i) for i in range(5, 55)]
        old = chat_history(store, a, before=recent["messages"][0]["cursor"])
        assert not old["has_more"]
        assert [m["text"] for m in old["messages"]] == list("01234")


def test_reconciled_stale_reservation_yields_to_new_real_observation(tmp_path):
    from freehand.hybrid.policy import PolicyLedger, QuotaWindow, Route, RouteRequest

    app = Service(tmp_path, tmp_path / "db/state.sqlite")
    a = app.post("projects", {"name": "A"})["project"]["id"]
    t = app.post("tasks", {"project_id": a, "title": "Work"})["task"]["id"]
    with Store(app.database) as store:
        attempt = store.start_attempt(t, "native", attempt_id="recover")
    now = time.time()
    with PolicyLedger(app.database.with_name("policy.sqlite3")) as ledger:
        scope = ("openai", "fixture", "pool", "default", "requests")
        assert ledger.observe(QuotaWindow(*scope, 1, now - 1, now + 90, None, "fixture"))
        route = Route("openai", "native", "fixture", "fixture", "pool", verified=True, billing="subscription")
        assert ledger.reserve(attempt["id"], [route], RouteRequest()).status == "ready"
        result = app.post("reconcile-stopped", {"task_id": t, "attempt_id": attempt["id"], "outcome": "partial",
                                               "evidence": "Observed stopped, no replay", "effects_known": True})
        assert result["reservation_settled"]
        assert ledger.choose([route], RouteRequest()).status == "wait"
        assert ledger.observe(QuotaWindow(*scope, 1, now + 1, now + 90, None, "fixture"))
        assert ledger.choose([route], RouteRequest(), now=now + 2).status == "ready"
