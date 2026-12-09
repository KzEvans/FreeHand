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


def test_bot_and_tasks_share_the_original_shell_without_recreating_chat(tmp_path, isolated_home, chrome_binary):
    from test_web_e2e import CDPPage

    httpd, hub = server.make_server(tmp_path)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    page = CDPPage(chrome_binary)
    try:
        page.call("Page.navigate", {"url": server.address(httpd, hub)})
        page.wait_for("document.getElementById('open-project-workbench')?.hidden === false")
        draft = "An unsent original Freehand draft"
        page.eval("window.originalComposer = document.getElementById('composer')")
        page.eval("document.getElementById('input').value = " + json.dumps(draft))
        click(page, "#open-project-bot")
        assert hub.hybrid is None
        assert page.eval("!document.getElementById('side').hidden")
        click(page, "#enable-project-workbench")
        iframe = "document.getElementById('project-workbench-frame')"
        page.wait_for(f"{iframe}.contentDocument?.getElementById('sync')?.dataset.ok === 'true'")
        assert page.eval("location.pathname === '/' && !location.search")
        assert page.eval(iframe + ".getAttribute('src')") == "/hybrid.html?embedded=1"
        doc = iframe + ".contentDocument"
        def inside(node):
            return f"{doc}.getElementById('{node}')"

        page.wait_for(inside("chat-dialog") + ".open")
        assert page.eval(inside("task-pane") + ".hidden")
        assert page.eval(inside("project-mast") + ".hidden")
        assert page.eval(inside("chat-title") + ".textContent") == "主 Bot"
        assert page.eval(inside("chat-text") + ".checkVisibility()")
        assert [node["id"] for node in page.eval(
            "[...document.querySelectorAll('.primary-nav:first-of-type button')].map(b=>({id:b.id}))"
        )] == ["open-project-bot", "show-conversations", "open-project-workbench",
               "open-project-library", "open-project-members"]
        assert hub.hybrid.get("projects", {})["projects"] == []
        page.eval(inside("chat-text") + ".value='Main Bot draft'")
        project = hub.hybrid.post("projects", {"name": "Fixture project"})["project"]["id"]
        hub.hybrid.post("tasks", {"title": "Fixture research task", "project_id": project})
        hub.hybrid.post("roles", {"name": "Fixture reviewer", "project_id": project})
        page.eval(inside("refresh") + ".click()")
        page.wait_for(inside("project") + ".value===" + json.dumps(project))
        page.eval(inside("chat-plan") + ".click()")
        assert page.eval(inside("plan-destination") + ".matches(':modal')")
        assert page.eval(inside("plan-project") + ".value") == ""
        page.eval(inside("plan-project") + ".value=" + json.dumps(project))
        page.eval(inside("plan-destination-form") + ".requestSubmit()")
        page.wait_for(inside("dialog") + ".matches(':modal')")
        page.eval(inside("dismiss") + ".click()")
        page.eval(inside("bot-show-tasks") + ".click()")
        page.wait_for(inside("index-rows") + ".textContent.includes('Fixture research task')")
        assert page.eval(inside("bot-pane") + ".hidden")
        assert page.eval("document.getElementById('open-project-workbench').getAttribute('aria-current')") == "page"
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
        click(page, "#open-project-bot")
        assert page.eval(inside("chat-text") + ".value") == "Main Bot draft"
        page.eval(inside("bot-model-settings") + ".click()")
        page.wait_for("Boolean(document.querySelector('dialog.settings[open] [data-section=models]'))")
        click(page, ".settings-close")
        assert hub.hybrid.get("main-chat", {})["messages"] == []
        assert hub.hybrid.get("chat", {"project_id": project})["messages"] == []
        assert hub.hybrid.get("board", {"project_id": project})["plans"] == []
        page.eval("document.documentElement.dataset.theme = 'light'")
        page.wait_for(f"getComputedStyle({iframe}.contentDocument.body).backgroundColor"
                      " === getComputedStyle(document.body).backgroundColor")
        click(page, "#close-project-workbench")
        assert page.eval("document.getElementById('project-workbench').hidden")
        assert page.eval("window.originalComposer === document.getElementById('composer')")
        assert page.eval("document.getElementById('input').value") == draft
        assert hub.hybrid is not None
        assert not page.exceptions and not page.console_errors
    finally:
        page.close()
        httpd.shutdown()
        httpd.server_close()
