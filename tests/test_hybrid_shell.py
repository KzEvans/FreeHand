"""Regression coverage for the native Freehand shell and its optional project pane."""
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from browser_ui import click
from freehand import server


def test_project_workbench_enable_requires_local_authenticated_opt_in(tmp_path, isolated_home):
    httpd, hub = server.make_server(tmp_path)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    headers = {"Authorization": f"Bearer {hub.token}", "Content-Type": "application/json"}
    try:
        assert server.address(httpd, hub).startswith(base + "/?token=")
        with pytest.raises(HTTPError) as error:
            urlopen(base + "/api/hybrid-status", timeout=3)
        assert error.value.code == 403

        def request(payload=None):
            data = None if payload is None else json.dumps(payload).encode()
            return json.load(urlopen(Request(base + "/api/hybrid-status", data=data, headers=headers), timeout=3))

        assert request() == {"enabled": False}
        with pytest.raises(HTTPError):
            request({"enabled": True, "config": "/outside/settings.json"})
        with pytest.raises(HTTPError) as denied:
            urlopen(base + "/hybrid.html", timeout=3)
        assert denied.value.code == 404
        assert request({"enabled": True}) == {"enabled": True}
        assert request({"enabled": True}) == {"enabled": True}
        assert request() == {"enabled": True}
        assert server.address(httpd, hub).startswith(base + "/?token=")
        with urlopen(base + "/hybrid.html", timeout=3) as standalone:
            assert "frame-ancestors 'none'" in standalone.headers["Content-Security-Policy"]
        with urlopen(base + "/hybrid.html?embedded=1", timeout=3) as inside:
            assert "frame-ancestors 'self'" in inside.headers["Content-Security-Policy"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_bot_reuses_the_native_composer_and_navigation_preserves_both_drafts(
        tmp_path, isolated_home, chrome_binary):
    from test_web_e2e import CDPPage

    httpd, hub = server.make_server(tmp_path)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    page = CDPPage(chrome_binary)
    try:
        page.navigate(server.address(httpd, hub))
        page.wait_for("document.getElementById('open-project-bot')?.checkVisibility()")
        page.set_viewport(1220, 830)
        draft = "An unsent original Freehand draft"
        page.eval("window.originalComposer = document.getElementById('composer')")
        page.eval("window.originalSend = document.getElementById('send')")
        page.eval("document.getElementById('input').value = " + json.dumps(draft))
        original = page.eval("document.getElementById('composer').getBoundingClientRect().toJSON()")
        click(page, "#open-project-bot")
        assert hub.hybrid is None
        click(page, "#enable-project-workbench")
        page.wait_for("document.querySelector('main[data-pane=bot] #bot-input')?.checkVisibility()")
        assert page.eval("document.getElementById('composer') === window.originalComposer")
        assert page.eval("document.getElementById('send') === window.originalSend")
        assert page.eval("document.getElementById('bot-log').checkVisibility()")
        bot = page.eval("document.getElementById('composer').getBoundingClientRect().toJSON()")
        assert abs(bot["left"] - original["left"]) <= 4
        assert abs(bot["width"] - original["width"]) <= 4
        assert bot["bottom"] <= 830
        assert page.eval("!document.getElementById('project-workbench-frame').checkVisibility()")
        assert page.eval("document.getElementById('show-conversations').textContent.trim()") == "Sessions"
        assert not page.eval("""Array.from(document.querySelectorAll('#head button'))
            .some(b=>b.checkVisibility() && /back|refresh/i.test(b.textContent + (b.title||'')))""")
        assert hub.hybrid.get("projects", {})["projects"] == []
        page.eval("""(() => {
          const input=document.getElementById('bot-input');
          input.value='Main Bot draft';
          input.dispatchEvent(new Event('input',{bubbles:true}));
        })()""")

        click(page, "#show-conversations")
        assert page.eval("document.getElementById('input').checkVisibility()")
        assert page.eval("document.getElementById('input').value") == draft
        click(page, "#open-project-bot")
        assert page.eval("document.getElementById('bot-input').value") == "Main Bot draft"
        for width, height in [(900, 680), (640, 580)]:
            page.set_viewport(width, height)
            assert page.eval("""(() => {
              const b=document.querySelector('#composer').getBoundingClientRect();
              return b.bottom<=innerHeight && b.right<=innerWidth && b.width>200;
            })()""")
        assert hub.hybrid.get("main-chat", {})["messages"] == []
        page.set_viewport(1220, 830)
        project = hub.hybrid.post("projects", {"name": "Plan fixture"})["project"]["id"]
        click(page, "#bot-actions")
        click(page, "#bot-plan")
        page.wait_for("document.querySelector('#dialog[open] .choices button')?.textContent.includes('Plan fixture')")
        assert hub.hybrid.get("board", {"project_id": project})["plans"] == []
        click(page, "#dialog .choices button")
        panel_doc = "document.getElementById('project-workbench-frame').contentDocument"
        page.wait_for(f"{panel_doc}?.getElementById('dialog')?.open && "
                      f"{panel_doc}?.getElementById('f-text')?.value === 'Main Bot draft'")
        assert hub.hybrid.get("board", {"project_id": project})["plans"] == []
        page.eval(f"{panel_doc}.getElementById('dismiss').click()")
        assert page.eval("""(() => {
          document.getElementById('open-project-bot').click();
          return document.getElementById('bot-log').getAnimations().some(a=>a.id==='pane-enter');
        })()""")
        assert page.eval("document.getElementById('bot-input').value") == "Main Bot draft"
        click(page, "#bot-model")
        click(page, "#bot-model-settings")
        page.wait_for("Boolean(document.querySelector('dialog.settings[open] [data-section=models]'))")
        click(page, ".settings-close")
        page.wait_for("!document.getElementById('send').disabled")
        click(page, "#send")
        page.wait_for("document.getElementById('bot-log').textContent.includes('Main Bot draft')")
        assert [row["text"] for row in hub.hybrid.get("main-chat", {})["messages"]] == ["Main Bot draft"]
        assert not hub.controllers
        click(page, "#show-conversations")
        assert page.eval("document.getElementById('input').value") == draft
        assert not page.exceptions and not page.console_errors
    finally:
        page.close()
        httpd.shutdown()
        httpd.server_close()


def test_project_views_have_no_connection_toolbar_and_respect_reduced_motion(
        tmp_path, isolated_home, chrome_binary):
    from test_web_e2e import CDPPage

    httpd, hub = server.make_server(tmp_path, hybrid=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    project = hub.hybrid.post("projects", {"name": "Fixture project"})["project"]["id"]
    hub.hybrid.post("tasks", {"title": "Fixture research task", "project_id": project})
    hub.hybrid.post("roles", {"name": "Fixture reviewer", "project_id": project})
    page = CDPPage(chrome_binary)
    try:
        page.call("Emulation.setEmulatedMedia", {"features": [
            {"name": "prefers-reduced-motion", "value": "reduce"},
        ]})
        page.navigate(server.address(httpd, hub))
        page.wait_for("document.getElementById('open-project-workbench')?.checkVisibility()")
        assert [node["id"] for node in page.eval(
            "[...document.querySelectorAll('.primary-nav:first-of-type button')].map(b=>({id:b.id}))"
        )] == ["open-project-bot", "show-conversations", "open-project-workbench",
               "open-project-library", "open-project-members"]
        click(page, "#open-project-workbench")
        iframe = "document.getElementById('project-workbench-frame')"
        doc = iframe + ".contentDocument"
        def inside(node):
            return f"{doc}.getElementById('{node}')"

        page.wait_for(f"{doc}?.getElementById('index-rows')?.textContent.includes('Fixture research task')")
        assert page.eval("location.pathname === '/' && !location.search")
        assert not page.eval(inside("refresh") + "?.checkVisibility()")
        assert not page.eval(inside("sync") + "?.checkVisibility()")
        assert page.eval("document.getAnimations().length === 0")
        page.eval(doc + ".querySelector('.index-entry button').click()")
        page.wait_for(inside("task-pane") + ".checkVisibility()")
        page.eval(inside("view") + ".click()")
        assert "Fixture research task" in page.eval(inside("tree") + ".textContent")
        page.eval(inside("add-task") + ".click()")
        assert page.eval(inside("dialog") + ".matches(':modal')")
        page.eval(inside("dismiss") + ".click()")
        click(page, "#open-project-library")
        page.wait_for(inside("index-rows") + ".textContent.includes('还没有已登记的资料')")
        click(page, "#open-project-members")
        page.wait_for(inside("index-rows") + ".textContent.includes('Fixture reviewer')")
        assert not page.exceptions and not page.console_errors
    finally:
        page.close()
        httpd.shutdown()
        httpd.server_close()
