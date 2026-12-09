"""Native Bot transport and rendering: real local HTTP + Chrome, synthetic offline provider only."""
import json
import threading
import time

from browser_ui import click
from freehand import server


def test_native_bot_manual_retry_keeps_identity_and_never_borrows_session_files(
        tmp_path, chrome_binary, monkeypatch):
    from test_web_e2e import CDPPage

    config = tmp_path / "route.json"
    gate = threading.Event()
    calls = []

    def quota(remaining):
        now = time.time()
        config.write_text(json.dumps({"runtimes": {"claude": {
            "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
            "quota_pool": "shared", "quota_unit": "requests", "model": "fixture", "models": ["fixture"],
            "observations": [{"window": "default", "remaining": remaining, "observed_at": now,
                              "valid_until": now + 120, "source": "offline-ui-fixture"}],
        }}}), encoding="utf-8")

    def runtime(runtime, prompt, **options):
        assert runtime == "claude" and options["proposal_only"] is True
        calls.append(prompt)
        yield {"kind": "started"}
        assert gate.wait(8)
        yield {"kind": "completed", "text": "**Done**. [Local example](./example.txt)\n\n```js\n42\n```"}

    quota(0)
    monkeypatch.setattr("freehand.hybrid.runtime.run_external", runtime)
    httpd, hub = server.make_server(tmp_path, hybrid=True, hybrid_config=config)
    other = hub.hybrid.post("projects", {"name": "Unrelated fixture"})["project"]["id"]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    page = CDPPage(chrome_binary)
    try:
        page.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
          window.botWrites=[];
          const original=window.fetch, timer=window.setInterval;
          window.setInterval=(fn,ms,...rest)=>timer(fn,ms===2500?180:ms,...rest);
          window.fetch=function(url,options={}) {
            if(options.method==='POST' && String(url).startsWith('/api/hybrid/main-chat')) {
              botWrites.push({url,body:JSON.parse(options.body)});
              if(botWrites.length===1) return Promise.reject(new TypeError('Synthetic network failure'));
            }
            return original.call(this,url,options);
          };
        """})
        page.navigate(server.address(httpd, hub))
        page.wait_for("document.querySelector('#open-project-bot')?.checkVisibility()")
        click(page, "#open-project-bot")
        page.wait_for("!!document.querySelector('#bot-log .welcome')")
        page.eval("""(()=>{let f=document.getElementById('bot-input');f.value='One actual turn';
          f.dispatchEvent(new Event('input',{bubbles:true}));})()""")
        click(page, "#send")
        page.wait_for("botWrites.length===1 && !document.getElementById('send').disabled")
        assert not hub.hybrid.get("main-chat", {})["messages"]
        assert page.eval("document.getElementById('bot-input').value") == "One actual turn"

        # Navigation/polling do not retry. A second, deliberate submission reuses the identity.
        click(page, "#show-conversations")
        click(page, "#open-project-bot")
        assert page.eval("botWrites.length") == 1
        click(page, "#send")
        page.wait_for("!!document.querySelector('#bot-log .bot-turn-state button')")
        writes = page.eval("botWrites")
        assert writes[0] == writes[1] and writes[0]["body"]["request_id"]
        assert set(writes[0]["body"]) == {"text", "runtime", "request_id"}
        assert not calls

        quota(10)
        click(page, "#bot-log .bot-turn-state button")
        page.wait_for("botWrites.length===3")
        click(page, "#show-conversations")
        gate.set()
        click(page, "#open-project-bot")
        page.wait_for("document.querySelector('#bot-log .say strong')?.textContent==='Done'")
        assert page.eval("document.querySelectorAll('#bot-log .you').length") == 1
        assert not page.eval("!!document.querySelector('#bot-log [data-file]')")
        click(page, "#bot-log [data-wrap]")
        assert page.eval("document.querySelector('#bot-log .code').classList.contains('wrap')")
        assert len(calls) == 1
        assert hub.hybrid.get("chat", {"project_id": other})["messages"] == []
        retry = page.eval("botWrites[2]")
        assert retry["url"] == "/api/hybrid/main-chat-retry" and set(retry["body"]) == {"task_id"}
        assert not page.exceptions and not page.console_errors
    finally:
        gate.set()
        page.close()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
