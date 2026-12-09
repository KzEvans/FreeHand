"""Exercise map layout in Node and the authenticated, offline Hybrid board in real Chromium."""
import json
import shutil
import subprocess
import threading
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
        page.call("Page.navigate", {"url": server.address(httpd, hub)})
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
