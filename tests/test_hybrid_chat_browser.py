"""Drive the project chat through authenticated real Chrome without a real model provider."""
import json
import threading
import time

from browser_ui import click, key
from freehand import server


def open_board(page, httpd, hub):
    page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
      window.chatRequests=[]; const original=window.fetch, interval=window.setInterval;
      window.setInterval=(fn,ms,...args)=>interval(fn,ms===2500?150:ms,...args);
      window.fetch=function(url,opts={}) {
        chatRequests.push({method:opts.method,path:String(url),body:opts.body?JSON.parse(opts.body):null});
        return original.call(this,url,opts);
      };"""})
    page.call("Page.navigate", {"url": server.address(httpd, hub, standalone_hybrid=True)})
    page.wait_for("document.getElementById('open-chat')?.disabled===false")


def test_chat_wait_retry_escape_and_project_scope(tmp_path, chrome_binary, monkeypatch):
    from test_web_e2e import CDPPage

    config = tmp_path / "local-chat.json"

    def quota(remaining):
        now = time.time()
        config.write_text(json.dumps({"runtimes": {"claude": {
            "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
            "quota_pool": "shared", "quota_unit": "requests", "model": "fixture", "models": ["fixture"],
            "observations": [{"window": "default", "remaining": remaining, "observed_at": now,
                              "valid_until": now + 120, "source": "browser-chat-fixture"}],
        }}}), encoding="utf-8")

    quota(0)
    release = threading.Event()
    fake_calls = []

    def fake(runtime, prompt, **options):
        assert runtime == "claude"
        assert options["proposal_only"] is True and options["resume_id"] is None
        fake_calls.append(prompt)
        yield {"kind": "started"}
        if not release.wait(5):
            raise AssertionError("browser never released fixture")
        yield {"kind": "completed", "text": "Scoped <b>answer</b> from the offline fixture."}

    monkeypatch.setattr("freehand.hybrid.runtime.run_external", fake)
    httpd, hub = server.make_server(tmp_path, hybrid=True, hybrid_config=config)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    a = hub.hybrid.post("projects", {"name": "Project Alpha"})["project"]["id"]
    b = hub.hybrid.post("projects", {"name": "Project Beta"})["project"]["id"]
    page = CDPPage(chrome_binary)
    try:
        open_board(page, httpd, hub)

        def select(ident, title):
            page.eval("(()=>{const select=document.getElementById('project'); select.value=" + json.dumps(ident)
                      + "; select.dispatchEvent(new Event('change'));})()")
            page.wait_for("document.getElementById('project-title').textContent===" + json.dumps(title))

        select(a, "Project Alpha")
        click(page, "#open-chat")
        page.wait_for("document.getElementById('chat-state').textContent==='还没有聊天消息。'")
        assert page.eval("chatRequests.filter(x=>x.method==='POST').length") == 0
        page.eval("document.getElementById('chat-text').value='Keep the Alpha discussion separate.'")
        click(page, "#chat-send")
        page.wait_for("Boolean(document.querySelector('.chat-user button'))")
        sent = page.eval("chatRequests.find(o=>o.path==='/api/hybrid/chat' && o.method==='POST').body")
        assert sent["project_id"] == a and sent["request_id"] and "direct" not in sent
        assert not fake_calls

        quota(10)
        click(page, ".chat-user button")
        page.wait_for("document.querySelector('.chat-user .tag')?.textContent==='正在生成回复'")
        key(page, "Escape")
        page.wait_for("!document.getElementById('chat-dialog').open")
        select(b, "Project Beta")
        click(page, "#open-chat")
        page.wait_for("document.getElementById('chat-state').textContent==='还没有聊天消息。'")
        release.set()
        page.wait_for("chatRequests.filter(o=>o.path.includes('project_id=" + b + "')).length>=2")
        assert page.eval("document.getElementById('chat-messages').childElementCount") == 0

        click(page, "#close-chat")
        select(a, "Project Alpha")
        click(page, "#open-chat")
        page.wait_for("document.querySelector('.chat-assistant .chat-copy')?.textContent.includes('<b>answer</b>')")
        assert page.eval("document.querySelector('.chat-assistant .chat-copy b')===null")
        assert len(fake_calls) == 1 and "Keep the Alpha discussion separate." in fake_calls[0]
        assert hub.hybrid.get("board", {"project_id": a})["plans"] == []
        assert hub.hybrid.get("chat", {"project_id": b})["messages"] == []
        click(page, "#chat-plan")
        page.wait_for("!document.getElementById('chat-dialog').open && document.getElementById('dialog').open")
        assert page.eval("document.getElementById('f-text').value") == ""
        assert page.eval("chatRequests.filter(o=>o.method==='POST').map(o=>o.path)") == [
            "/api/hybrid/chat", "/api/hybrid/chat-retry",
        ]
        assert not page.exceptions and not page.console_errors
    finally:
        release.set()
        page.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


def test_chat_loads_earlier_messages_without_duplicates_or_writes(tmp_path, chrome_binary, monkeypatch):
    from test_web_e2e import CDPPage

    httpd, hub = server.make_server(tmp_path, hybrid=True)
    project = hub.hybrid.post("projects", {"name": "History fixture"})["project"]["id"]
    get = hub.hybrid.get
    messages = [
        {"role": "assistant" if i % 2 == 0 else "user", "text": f"Message {i}", "cursor": i,
         "created": "2026-12-08T10:00:00.000000+00:00", "task_id": str(i)}
        for i in range(1, 53)
    ]

    def get_fixture(endpoint, query):
        if endpoint != "chat":
            return get(endpoint, query)
        assert project == query["project_id"]
        rows = [row for row in messages if row["cursor"] < int(query.get("before", "99999"))]
        return {"messages": rows[-50:], "has_more": len(rows) > 50}

    monkeypatch.setattr(hub.hybrid, "get", get_fixture)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    page = CDPPage(chrome_binary)
    try:
        open_board(page, httpd, hub)
        click(page, "#open-chat")
        page.wait_for("document.getElementById('chat-messages').childElementCount===50")
        assert page.eval("document.querySelector('.chat-turn').dataset.cursor") == "3"
        page.wait_for("document.getElementById('chat-older').disabled===false")
        click(page, "#chat-older")
        page.wait_for("document.getElementById('chat-messages').childElementCount===52")
        assert page.eval("Array.from(document.querySelectorAll('.chat-turn'),n=>Number(n.dataset.cursor))") == [
            *range(1, 53),
        ]
        page.wait_for("document.getElementById('chat-refresh').disabled===false")
        click(page, "#chat-refresh")
        assert page.eval("document.getElementById('chat-messages').childElementCount") == 52
        assert page.eval("document.getElementById('chat-older').hidden && !chatRequests.some(o=>o.method==='POST')")
        assert not page.exceptions and not page.console_errors
    finally:
        page.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
