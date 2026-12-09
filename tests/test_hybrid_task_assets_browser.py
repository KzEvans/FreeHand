"""Exercise explicit task asset controls in Chrome using an inert local API fixture."""
import json
import threading

from browser_ui import click
from freehand import server


def test_task_asset_control_and_literal_preview(tmp_path, chrome_binary, monkeypatch):
    from test_web_e2e import CDPPage

    httpd, hub = server.make_server(tmp_path, hybrid=True)
    project = hub.hybrid.post("projects", {"name": "Task assets fixture"})["project"]["id"]
    task = hub.hybrid.post("tasks", {"project_id": project, "title": "Prepare an outline"})["task"]["id"]
    get = hub.hybrid.get
    artifact = {"id": "outline", "task_id": task, "path": "out/outline.md", "size": 50, "version": "sha256:"+"a"*64}
    worktree = {"task_id": task, "path": "worktrees/outline", "base": "d"*40, "branch": "asset-fixture"}
    seen, writes = [], []

    def read(endpoint, query):
        if endpoint == "artifacts":
            assert query["project_id"] == project
            seen.append(dict(query))
            if query.get("artifact_id"):
                assert query["artifact_id"] == artifact["id"] and query["excerpt"] == "1"
                if query.get("offset") == "0":
                    page = {"text": "Excerpt <b>one</b>", "next_offset": 22, "has_more": True}
                else:
                    assert query["offset"] == "22"
                    page = {"text": "Excerpt two", "next_offset": None, "has_more": False}
                return {"artifact": artifact, "page": page}
            return {"artifacts": [artifact] if "register-artifact" in writes else []}
        value = get(endpoint, query)
        if endpoint == "board" and "task-worktree" in writes:
            value["worktrees"] = [worktree]
        return value

    def write(endpoint, data):
        if endpoint == "task-worktree":
            assert data == {"task_id": task, "workspace": ".", "base": worktree["base"]}
            writes.append(endpoint)
            return {"worktree": worktree}
        if endpoint == "register-artifact":
            assert data == {"task_id": task, "workspace": ".", "path": artifact["path"]}
            writes.append(endpoint)
            return {"artifact": artifact}
        raise AssertionError(f"Unexpected mutation: {endpoint}")

    monkeypatch.setattr(hub.hybrid, "get", read)
    monkeypatch.setattr(hub.hybrid, "post", write)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    page = CDPPage(chrome_binary)
    try:
        page.call("Page.navigate", {"url": server.address(httpd, hub, standalone_hybrid=True)})
        page.wait_for("document.getElementById('project-title')?.textContent==='Task assets fixture'")

        def click_label(label, scope="#inspector"):
            found = page.eval("(() => { const b=Array.from(document.querySelectorAll(" + json.dumps(scope+" button")
                              + ")).find(b=>b.textContent===" + json.dumps(label, ensure_ascii=False)
                              + "); if(!b || b.disabled) return false; b.click(); return true; })()")
            assert found, f"Missing or disabled control: {label}"

        click_label("项目产物")
        page.wait_for("document.querySelector('.artifact-pane')?.textContent==='没有已登记产物。'")
        assert len(seen) == 1 and not writes
        click(page, "#dismiss")
        click(page, "#view")
        click(page, f"#tree button[data-id='{task}']")
        click_label("创建隔离工作树")
        page.eval("document.getElementById('f-base').value='HEAD'")
        assert page.eval("document.getElementById('form').checkValidity()") is False
        assert writes == []
        page.eval("document.getElementById('f-base').value=" + json.dumps(worktree["base"]))
        click(page, "#submit")
        page.wait_for("document.querySelector('#inspector').textContent.includes('asset-fixture')")
        assert writes == ["task-worktree"]

        click_label("登记产物")
        page.eval("document.getElementById('f-path').value=" + json.dumps(artifact["path"]))
        assert writes == ["task-worktree"]
        click(page, "#submit")
        page.wait_for("document.getElementById('notice-text').textContent.includes('文件指纹已登记')"
                      " && !document.getElementById('refresh').disabled")
        click_label("查看登记产物")
        page.wait_for("Boolean(document.querySelector('.artifact-entry'))")
        assert not any("artifact_id" in call for call in seen)
        click(page, ".artifact-entry button")
        page.wait_for("document.querySelector('.artifact-text')?.textContent==='Excerpt <b>one</b>'")
        assert page.eval("document.querySelector('.artifact-text b')===null")
        click_label("下一段", "#dialog")
        page.wait_for("document.querySelector('.artifact-text')?.textContent==='Excerpt two'")
        assert [r["offset"] for r in seen if "offset" in r] == ["0", "22"]
        assert writes == ["task-worktree", "register-artifact"]
        assert not page.exceptions and not page.console_errors
    finally:
        page.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
