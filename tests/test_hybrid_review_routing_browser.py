"""Exercise text-only routing, scoped attachments and intentional write reviews in Chrome."""
import json
import threading

from browser_ui import click
from freehand import server


def test_text_routes_and_no_display_receipt_for_write_plan(tmp_path, chrome_binary, monkeypatch):
    from test_web_e2e import CDPPage

    httpd, hub = server.make_server(tmp_path, hybrid=True)
    project = hub.hybrid.post("projects", {"name": "Independent project"})["project"]["id"]
    task = hub.hybrid.post("tasks", {"project_id": project, "title": "Manual source choice"})["task"]["id"]
    original_get = hub.hybrid.get
    runtime = [
        {"id": "claude", "status": "configured", "text_only": True, "default_model": "fixture-claude",
         "models": [{"id": "fixture-claude", "efforts": ["high"]}]},
        {"id": "native", "status": "configured", "text_only": True, "default_model": "fixture-native",
         "models": [{"id": "fixture-native", "efforts": ["low", "max"]}]},
        {"id": "agy", "status": "configured", "text_only": False, "models": [{"id": "ineligible"}]},
        {"id": "auto", "status": "policy-gated", "text_only": True},
    ]
    receipts = [{"id": f"{i:064x}", "project_id": project, "path": f"materials/doc-{i}.md",
                 "version": "sha256:" + "b"*64} for i in range(1, 6)]
    foreign = {"id": "f"*64, "project_id": "other-project", "path": "foreign-example.md"}
    posts = []
    plan_id, digest = "write-plan-fixture", "a"*64
    exact = "output.write_text · hybrid-output/out  plan.md"

    def get(endpoint, query):
        if endpoint == "capabilities":
            return {"runtimes": runtime}
        if endpoint == "chat":
            assert query["project_id"] == project
            return {"messages": [], "has_more": False}
        if endpoint == "artifacts":
            assert query == {"project_id": project}
            return {"artifacts": receipts + [foreign]}
        board = original_get(endpoint, query)
        if endpoint == "board":
            bot = next((b for p, b in posts if p == "bot"), None)
            if bot:
                origin = "bot-" + bot["request_id"]
                board["tasks"].append({"id": origin, "title": "Origin", "status": "partial"})
                board["plans"].append({
                    "id": plan_id, "project_id": project, "origin_task_id": origin, "title": "Scoped write",
                    "revision": 1, "digest": digest, "dispatch_options": {"direct": True},
                    "task_ids": {}, "status": "approved" if any(p == "plan-review" for p, _ in posts) else "pending",
                    "nodes": [
                        {"id": "w", "title": "Write report", "mode": "workflow", "depends_on": [],
                         "instruction": "Write approved fixture output only.",
                         "workflow": {"id": "write", "title": "Write a fixture", "digest": "c"*64,
                                      "mutating": True, "steps": [exact]}},
                        {"id": "r", "title": "Discuss evidence", "mode": "text", "depends_on": [],
                         "artifact_ids": bot["artifact_ids"][:1]},
                    ],
                })
        return board

    def post(endpoint, data):
        posts.append((endpoint, data))
        if endpoint == "chat":
            return {"status": "quota_limited", "reason": "Fixture: waiting for quota"}
        if endpoint == "bot":
            return {"task": {"id": "bot-" + data["request_id"]}, "status": "running"}
        return {"dispatch": {"started": [], "held": []}}

    monkeypatch.setattr(hub.hybrid, "get", get)
    monkeypatch.setattr(hub.hybrid, "post", post)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    page = CDPPage(chrome_binary)
    try:
        page.call("Page.navigate", {"url": server.address(httpd, hub, standalone_hybrid=True)})
        page.wait_for("document.getElementById('open-chat')?.disabled===false")

        def fill(ident, value, change=False):
            page.eval("(() => { const field=document.getElementById(" + json.dumps(ident)
                      + "); field.value=" + json.dumps(value)
                      + ("; field.dispatchEvent(new Event('change'))" if change else "") + "; })()")

        def options(ident):
            return page.eval("[...document.getElementById(" + json.dumps(ident) + ").options].map(o=>o.value)")

        click(page, "#open-chat")
        page.wait_for("document.getElementById('chat-runtime')?.options.length===3")
        assert options("chat-runtime") == ["claude", "native", "auto"]
        assert page.eval("document.getElementById('chat-runtime').value") == "claude"
        assert options("chat-model") == ["", "fixture-claude"]
        fill("chat-runtime", "native", True)
        assert options("chat-model") == ["", "fixture-native"]
        fill("chat-model", "fixture-native", True)
        assert options("chat-effort") == ["", "low", "max"]
        fill("chat-effort", "max")
        fill("chat-text", "Use the selected text account.")
        click(page, "#chat-send")
        page.wait_for("document.getElementById('chat-state').textContent.includes('Fixture: waiting for quota')")
        chat = posts[-1][1]
        assert posts[-1][0] == "chat"
        assert (chat["runtime"], chat["model"], chat["effort"]) == ("native", "fixture-native", "max")

        fill("chat-runtime", "auto", True)
        assert options("chat-model") == options("chat-effort") == [""]
        fill("chat-text", "Use only a compliant automatic route.")
        click(page, "#chat-send")
        page.wait_for("!document.getElementById('chat-send').disabled")
        auto = posts[-1][1]
        assert auto["runtime"] == "auto" and "model" not in auto and "effort" not in auto
        click(page, "#chat-plan")
        page.wait_for("document.getElementById('dialog').open")
        assert options("f-runtime") == ["claude", "native", "auto"]
        assert page.eval("document.getElementById('f-runtime').value") == "claude"
        fill("f-model", "fixture-claude", True)
        fill("f-effort", "high")
        fill("f-text", "Consider only the explicitly selected fixture material.")
        click(page, "#bot-artifact-title")
        page.wait_for("document.querySelectorAll('#bot-artifact-choices input').length===5")
        assert "foreign-example" not in page.eval("document.getElementById('bot-artifact-choices').textContent")
        assert len(posts) == 2
        for index in range(1, 5):
            click(page, f"#bot-artifact-choices label:nth-child({index}) input")
        assert page.eval("document.querySelector('#bot-artifact-choices label:nth-child(5) input').disabled") is True
        click(page, "#bot-artifact-choices label:nth-child(1) input")
        click(page, "#bot-artifact-choices label:nth-child(5) input")
        click(page, "#f-direct")
        click(page, "#submit")
        page.wait_for("Boolean(document.querySelector('[data-plan-status=pending] [data-open-plan]'))")
        assert [p for p, _ in posts] == ["chat", "chat", "bot"]
        bot = posts[-1][1]
        assert bot["project_id"] == project and bot["direct"] is True
        assert (bot["runtime"], bot["model"], bot["effort"]) == ("claude", "fixture-claude", "high")
        assert bot["artifact_ids"] == [r["id"] for r in receipts[1:]]

        page.eval("new Promise(resolve=>setTimeout(resolve,350))")
        assert not page.eval("Boolean(document.querySelector('.direct-plan'))")
        click(page, "[data-plan-status=pending] [data-open-plan]")
        assert exact in page.eval("document.querySelector('.plan-preview').textContent")
        assert "已批准后执行受限写入" in page.eval("document.querySelector('.plan-preview').textContent")
        assert page.eval("document.getElementById('submit').textContent") == "确认写入范围并批准"
        page.wait_for("document.querySelector('.plan-preview').textContent.includes('materials/doc-2.md')")
        assert [p for p, _ in posts] == ["chat", "chat", "bot"]
        click(page, "#submit")
        page.wait_for("Boolean(document.querySelector('[data-plan-status=approved]'))")
        assert [p for p, _ in posts] == ["chat", "chat", "bot", "plan-review"]
        assert posts[-1][1] == {"project_id": project, "plan_id": plan_id, "decision": "approved",
                                "revision": 1, "digest": digest}
        click(page, "#view")
        click(page, f"#tree button[data-id='{task}']")
        run_action = """
          Array.from(document.querySelectorAll('#inspector button')).find(b=>b.textContent==='运行任务').click()
        """
        page.eval(run_action)
        page.wait_for("Boolean(document.getElementById('f-artifact_id'))")
        assert not page.eval("document.getElementById('f-inherit_sources').checked")
        click(page, "#f-inherit_sources")
        click(page, "#submit")
        page.wait_for("!document.getElementById('dialog').open && !document.getElementById('refresh').disabled")
        assert posts[-1][0] == "run" and posts[-1][1]["inherit_sources"] is True
        assert posts[-1][1]["artifact_ids"] == []

        page.eval(run_action)
        click(page, "#f-inherit_sources")
        page.wait_for("Boolean(document.getElementById('f-artifact_id'))")
        fill("f-artifact_id", receipts[0]["id"], True)
        assert page.eval("document.getElementById('f-inherit_sources').disabled") is True
        click(page, "#submit")
        page.wait_for("!document.getElementById('dialog').open && !document.getElementById('refresh').disabled")
        assert posts[-1][0] == "run" and posts[-1][1]["inherit_sources"] is False
        assert posts[-1][1]["artifact_ids"] == [receipts[0]["id"]]
        assert not page.exceptions and not page.console_errors
    finally:
        page.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
