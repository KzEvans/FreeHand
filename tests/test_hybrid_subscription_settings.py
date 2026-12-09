"""Native model settings expose the two CLI subscriptions without touching credentials or running a model."""
import json
import shlex
from pathlib import Path

import pytest

import test_web_e2e as e2e
import test_workbench as wb
from test_web_workbench import start
from freehand.hybrid import runtime, subscription_connections
from freehand.runtime import auth

client = wb.client
chrome_page = e2e.chrome_page


def test_subscription_probe_is_explicit_authenticated_and_redacted(client, monkeypatch):
    calls = []

    def fake_probe(key, cwd):
        assert key == "claude" and Path(cwd).is_dir() and Path(cwd) != client.hub.cwd
        calls.append(key)
        return {"installed": True, "auth": "subscription", "version": "2.1.341", "individual_subscription": True,
                "ready": True, "reason": "Confirm account scope and no-credit policy", "token": "private-fixture",
                "quota": {"secret": "must-not-appear"}, "bearer": "another-secret"}

    monkeypatch.setattr(runtime, "probe", fake_probe)
    endpoint, query = "/api/subscription-connection", {"action": "check", "runtime": "claude"}
    assert client.request(endpoint, query, token=False)[0] == 403
    assert client.request(endpoint, query, headers={"Origin": "https://foreign.example"})[0] == 403
    assert client.request(endpoint, {**query, "args": ["--help"]})[0] == 409
    assert client.request(endpoint, {**query, "runtime": "anything"})[0] == 409
    assert client.request(endpoint, {"runtime": "claude", "action": "login"})[0] == 409
    assert not calls
    status, data = client.request(endpoint, query)
    assert status == 200 and data["login_detected"] and not data["policy_configured"]
    assert data["quota_reported"] and data["individual"]
    assert "token" not in data and "private-fixture" not in json.dumps(data) and "must-not-appear" not in json.dumps(data)
    assert calls == ["claude"] and not (auth.home() / "hybrid" / "settings.json").exists()


def test_finder_path_and_fixed_terminal_handoff(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.sys, "platform", "darwin")
    home = tmp_path / "home with spaces"
    localbin = home / ".local" / "bin"
    localbin.mkdir(parents=True)
    exe = localbin / "agy"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("GEMINI_API_KEY", "RED-FIXTURE")
    calls = []

    def open_terminal(args, **kwargs):
        assert args[:3] == ["/usr/bin/open", "-b", "com.apple.Terminal"]
        file = Path(args[-1])
        try:
            assert file.suffix == ".command" and file.stat().st_mode & 0o777 == 0o700
            content = file.read_text()
            assert content.startswith("#!/bin/sh\n") and shlex.join([str(exe), "acp", "--login"]) in content
            assert "RED-FIXTURE" not in content and "/usr/bin/env -i" in content
        finally:
            file.unlink()
        calls.append(1)

    monkeypatch.setattr(subscription_connections.subprocess, "run", open_terminal)
    assert subscription_connections.action(None, {"action": "login", "runtime": "agy"}) == {"launched": True}
    assert calls == [1]
    with pytest.raises(ValueError):
        subscription_connections.action(None, {"action": "login", "runtime": "agy", "cmd": "whoami"})
    assert calls == [1]


def test_original_model_settings_show_cli_cards_without_api_keys_or_automatic_probe(client, chrome_page, monkeypatch):
    calls = []

    def offline(key, cwd):
        calls.append(key)
        return {"runtime": key, "installed": True, "auth": "subscription", "version": "1.5.27",
                "quota": {"groups": [{"label": "hidden", "remaining": 7}]}, "overages": "local_off",
                "ready": True, "observed_at": 4, "reason": "Use AI Credits is explicitly off."}

    monkeypatch.setattr(runtime, "probe", offline)
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("void openSettings('account', 'pick')")
    chrome_page.wait_for("document.querySelector('[data-subscription=agy]')?.checkVisibility()")
    assert chrome_page.eval("document.querySelector('[data-subscription=claude]').textContent.includes('Claude Code')")
    chrome_page.eval("document.querySelector('[data-subscription=claude]').click()")
    assert "does not offer Claude.ai sign-in" in chrome_page.eval("document.querySelector('.models-simple').textContent")
    assert not chrome_page.eval("document.querySelector('[data-subscription-login=claude]')")
    chrome_page.eval("document.querySelector('.models-simple .back-link').click()")
    chrome_page.eval("document.querySelector('[data-subscription=agy]').click()")
    assert chrome_page.eval("document.querySelector('.models-simple').textContent.includes('agy acp --login')")
    assert not calls and not chrome_page.eval("document.querySelector('.models-simple input[type=password]')")
    chrome_page.eval("document.querySelector('[data-subscription-check=agy]').click()")
    chrome_page.wait_for("document.querySelector('[data-subscription-status=agy]')?.textContent.includes('1.5.27')")
    output = chrome_page.eval("document.querySelector('[data-subscription-status=agy]').textContent")
    assert "Official CLI sign-in detected" in output and "Billing policy not configured" in output
    assert calls == ["agy"] and client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions
