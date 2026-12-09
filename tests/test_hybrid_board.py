"""Exercise map layout in Node and the authenticated, offline Hybrid board in real Chromium."""
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from browser_ui import click
from freehand import server


def test_map_keeps_hierarchy_dependencies_and_attempts_distinct():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is unavailable")
    script = Path(__file__).resolve().parents[1] / "src/freehand/web/hybrid.js"
    code = r"""
    const {scene, safeHref} = require(process.argv[1]);
    const assert = require("node:assert/strict");
    const rows = [{id:"a",title:"Review"},{id:"b",parent_id:"a",title:"Evidence"},
                  {id:"c",title:"Independent"}];
    const board = {tasks:rows, dependencies:[{task_id:"b",depends_on:"c"}],
                   attempts:[{id:"attempt-1",task_id:"a"},{id:"attempt-2",task_id:"a"}]};
    const full = scene(board);
    assert.deepEqual(full.rows.map(r=>r.id),["","a","b","c"]);
    assert.deepEqual(full.hierarchy,[["","a"],["a","b"],["","c"]]);
    assert.deepEqual(full.dependencies,[["c","b"]]);
    assert.equal(full.pos.get("").x < full.pos.get("a").x,true);
    const hidden = scene(board,{},new Set(["a"]));
    assert.equal(hidden.pos.has("b"),false);
    const filtered = scene(board,{q:"Evidence"},new Set(["a"]));
    assert.deepEqual(filtered.rows.map(r=>r.id),["","a","b"]);
    assert.equal(filtered.matches.has("a"),false);
    assert.equal(safeHref("javascript:alert(1)"),null);
    assert.equal(safeHref("file:///tmp/secrets"),null);
    assert.equal(safeHref("https://example.org/evidence"),"https://example.org/evidence");
    """
    subprocess.run([node, "-e", code, str(script)], check=True, timeout=15)


def test_hybrid_browser_project_tasks_graph_and_unverified_run(tmp_path, isolated_home, chrome_binary):
    from test_web_e2e import CDPPage

    httpd, hub = server.make_server(tmp_path, hybrid=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    page = CDPPage(chrome_binary)
    try:
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
          window.hybridWrites=[]; const original=window.fetch;
          window.fetch=function(url,opts={}) {
            if(opts.method==="POST") window.hybridWrites.push(String(url));
            return original.call(this,url,opts);
          };"""})
        page.call("Page.navigate", {"url": server.address(httpd, hub, standalone_hybrid=True)})
        page.wait_for("document.getElementById('sync')?.dataset.ok === 'true'")
        assert "?token=" not in page.eval("location.href")
        page.wait_for("document.getElementById('empty-title').textContent==='从一个项目开始'")
        click(page, "#add-project")
        page.eval("document.getElementById('f-name').value='Research board'")
        click(page, "#submit")
        page.wait_for("document.getElementById('project-title').textContent==='Research board'")
        assert page.eval("document.querySelectorAll('#map g.root').length") == 1

        def add_task(title, parent=None):
            click(page, "#add-task")
            page.eval("document.getElementById('f-title').value=" + json.dumps(title))
            page.eval("document.getElementById('f-parent_id').value=" + json.dumps(parent or ""))
            click(page, "#submit")
            page.wait_for("document.querySelector('#inspector h3').textContent===" + json.dumps(title))
            return page.eval("document.querySelector('#map g.active').dataset.id")

        a = add_task("A")
        b = add_task("B", a)
        assert a != b
        inspect_action = """(name) => [...document.querySelectorAll("#inspector button")]
            .find(b=>b.textContent===name).click()"""
        page.eval(f"({inspect_action})('新建临时角色')")
        page.eval("document.getElementById('f-name').value='researcher'")
        click(page, "#submit")
        page.wait_for("document.querySelector('#inspector').textContent.includes('researcher')")
        page.eval(f"({inspect_action})('调整优先级')")
        page.eval("document.getElementById('f-priority').value='9'")
        click(page, "#submit")
        page.wait_for("[...document.querySelectorAll('.datum')].some(n=>n.textContent==='优先级9')")
        page.eval(f"({inspect_action})('指派角色')")
        page.wait_for("document.getElementById('f-role_id')?.selectedOptions[0]?.textContent==='researcher'")
        click(page, "#dismiss")
        page.wait_for("!document.getElementById('dialog').open")
        page.eval(f"({inspect_action})('设置依赖')")
        page.wait_for("document.getElementById('dialog').open && Boolean(document.getElementById('f-depends_on'))")
        page.eval("document.getElementById('f-depends_on').value=" + json.dumps(a)
                  + "; document.getElementById('form').requestSubmit()")
        page.wait_for("document.querySelectorAll('#map .link.dep').length===1")
        writes = page.eval("hybridWrites.length")
        click(page, "#zoom-in")
        click(page, "#fit")
        click(page, "#view")
        page.wait_for("!document.getElementById('tree').hidden")
        assert page.eval("document.querySelectorAll('#tree [data-id]').length") == 3
        click(page, "#view")
        click(page, "#refresh")
        page.wait_for("document.querySelectorAll('#map g.node').length===3")
        assert page.eval("hybridWrites.length") == writes
        page.eval(f"({inspect_action})('运行任务')")
        assert page.eval("document.getElementById('f-fast').disabled")
        assert page.eval("document.getElementById('f-workspace').value") == "."
        click(page, "#submit")
        page.wait_for("document.querySelector('#inspector .tag').textContent==='等待额度'")
        assert page.eval("hybridWrites.filter(u=>u.endsWith('/run')).length") == 1
        assert hub.hybrid.active == {}
        assert not page.exceptions and not page.console_errors
    finally:
        page.close()
        httpd.shutdown()
        httpd.server_close()


def test_hybrid_browser_review_direct_display_and_memory(tmp_path, isolated_home, chrome_binary, monkeypatch):
    from test_web_e2e import CDPPage

    config, vault = tmp_path / "config.json", tmp_path / "vault"
    vault.mkdir()

    def quota(remaining):
        now = time.time()
        config.write_text(json.dumps({"obsidian_vault": str(vault), "runtimes": {"claude": {
            "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
            "quota_pool": "shared", "quota_unit": "requests", "model": "fixture", "models": ["fixture"],
            "observations": [{"window": "default", "remaining": remaining, "observed_at": now,
                              "valid_until": now + 120, "source": "browser-test"}],
        }}}))

    quota(1)
    calls = []

    def fixture(runtime, prompt, **options):
        assert runtime == "claude" and options["proposal_only"] is True
        planning = "Draft a plan for human review" in prompt
        calls.append("plan" if planning else "worker")
        yield {"kind": "started"}
        nodes = [
            {"id": "draft", "title": "Write the outline", "instruction": "Use provided facts only.",
             "mode": "text", "depends_on": []},
            {"id": "desktop", "title": "Check the local file", "instruction": "Review the user's local evidence.",
             "mode": "manual", "parent_id": "draft", "depends_on": ["draft"]},
        ]
        yield {"kind": "completed", "text": json.dumps({"title": "Offline planning fixture", "nodes": nodes})
               if planning else "Candidate outline"}

    monkeypatch.setattr("freehand.hybrid.runtime.run_external", fixture)
    httpd, hub = server.make_server(tmp_path, hybrid=True, hybrid_config=config)
    project = hub.hybrid.post("projects", {"name": "Plan review fixture"})["project"]["id"]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    page = CDPPage(chrome_binary)
    try:
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
          window.hybridWrites=[]; const original=window.fetch, interval=window.setInterval;
          window.setInterval=(fn,ms,...args)=>interval(fn,ms===9000?400:ms,...args);
          window.fetch=function(url,opts={}) {
            if(opts.method==='POST') {
              const title=document.querySelector('.direct-plan h5');
              const r=title?.getBoundingClientRect();
              hybridWrites.push({path:String(url), body:JSON.parse(opts.body),
                 visible:Boolean(r && title.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)))});
            }
            return original.call(this,url,opts);
          };"""})
        page.call("Page.navigate", {"url": server.address(httpd, hub, standalone_hybrid=True)})
        page.wait_for("document.getElementById('project-title')?.textContent === 'Plan review fixture'")

        def click_label(label):
            page.eval("[...document.querySelectorAll('button')].find(b=>!b.hidden && b.textContent==="
                      + json.dumps(label, ensure_ascii=False) + ").click()")

        def plan_request(text, direct=False):
            click_label("让主 bot 拟计划")
            assert page.eval("document.getElementById('f-direct').checked") is False
            page.eval("document.getElementById('f-text').value=" + json.dumps(text))
            if direct:
                click(page, "#f-direct")
            click(page, "#submit")

        plan_request("Make a reviewable plan")
        page.wait_for("Boolean(document.querySelector('[data-plan-status=pending] [data-open-plan]'))")
        assert calls == ["plan"]
        assert page.eval("hybridWrites.map(x=>x.path)") == ["/api/hybrid/bot"]
        click(page, "[data-plan-status=pending] [data-open-plan]")
        assert page.eval("document.querySelectorAll('.plan-node').length") == 2
        assert page.eval("document.querySelector('.plan-preview').textContent.includes('前置依赖Write the outline')")
        assert page.eval("document.querySelector('.plan-preview').textContent.includes('手动任务 · 需另行确认')")
        click(page, "#dismiss")
        click(page, "#refresh")
        page.wait_for("!document.getElementById('dialog').open")
        assert page.eval("hybridWrites.length") == 1
        click(page, "[data-plan-status=pending] [data-open-plan]")
        plan = hub.hybrid.get("board", {"project_id": project})["plans"][0]
        click(page, "#submit")
        page.wait_for("Boolean(document.querySelector('[data-plan-status=approved] [data-open-plan]'))")
        approval = page.eval("hybridWrites.find(o=>o.path.endsWith('plan-review')).body")
        assert approval == {"project_id": project, "plan_id": plan["id"], "revision": plan["revision"],
                            "digest": plan["digest"], "decision": "approved"}
        assert calls == ["plan"]  # No subscription quota remains after generating the proposal.
        quota(20)
        click(page, "[data-plan-status=approved] [data-open-plan]")
        assert page.eval("document.getElementById('submit').textContent") == "确认调度待办"
        assert calls == ["plan"]  # Merely opening the action still does not dispatch.
        click(page, "#submit")
        draft_id = hub.hybrid.get("board", {"project_id": project})["plans"][0]["task_ids"]["draft"]
        draft_node = json.dumps(f'[data-id="{draft_id}"] .node-led.partial')
        page.wait_for("!document.getElementById('dialog').open && Boolean(document.querySelector(" + draft_node + "))")
        click(page, "[data-plan-status=approved] [data-open-plan]")
        page.wait_for("document.querySelector('.plan-node button')?.textContent.includes('待人工验收')")
        assert calls == ["plan", "worker"]
        click(page, ".plan-node button")
        assert "运行任务" not in page.eval("document.querySelector('#inspector').textContent")
        click_label("记录验收")
        page.eval("document.getElementById('f-evidence').value='Verified synthetic outline against provided text.'")
        click(page, "#submit")
        page.wait_for("document.querySelector('#inspector .tag')?.textContent==='已验收'")
        click_label("提议项目记忆")
        page.eval("document.getElementById('f-text').value='Verified synthetic note with explicit scope.'")
        click(page, "#submit")
        page.wait_for("document.getElementById('notice-text').textContent.includes('已暂存')")
        click(page, "#map g.root")
        click_label("项目记忆")
        click_label("记忆候选")
        page.wait_for("Boolean(document.querySelector('[data-memory-id]'))")
        click(page, "[data-memory-id]")
        page.wait_for("document.querySelector('.memory-page')?.textContent.includes('Verified synthetic note')")
        assert hub.hybrid.get("memory", {"project_id": project})["notes"] == []
        click(page, "#submit")
        page.wait_for("document.getElementById('notice-text').textContent.includes('已发布')")
        assert len(hub.hybrid.get("memory", {"project_id": project})["notes"]) == 1

        click(page, "[data-plan-status=approved] [data-open-plan]")
        click_label("继续这项计划")
        assert page.eval("document.getElementById('f-direct').checked") is False
        page.eval("document.getElementById('f-text').value='Show the follow-up plan and run only text steps.'")
        click(page, "#f-direct")
        click(page, "#submit")
        page.wait_for("hybridWrites.some(o=>o.path.endsWith('plan-presented'))")
        continued = page.eval("hybridWrites.filter(o=>o.path.endsWith('/bot')).at(-1).body")
        assert continued["prior_plan_id"] == plan["id"] and continued["direct"] is True
        recorded = page.eval("hybridWrites.filter(o=>o.path.endsWith('plan-presented'))")
        assert len(recorded) == 1 and recorded[0]["visible"] is True
        assert recorded[0]["body"]["plan_id"] != plan["id"]
        page.wait_for("document.getElementById('notice-text').textContent.includes('计划已展示并提交调度')")
        page.wait_for("!document.getElementById('refresh').disabled")
        click(page, "#refresh")
        assert page.eval("hybridWrites.filter(o=>o.path.endsWith('plan-presented')).length") == 1
        assert calls == ["plan", "worker", "plan", "worker"]
        board = hub.hybrid.get("board", {"project_id": project})
        assert sum(t["title"] == "Check the local file" and t["status"] == "queued" for t in board["tasks"]) == 2
        assert not page.exceptions and not page.console_errors
    finally:
        page.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
