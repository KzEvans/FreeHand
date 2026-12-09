"""Documented model controls and bounded observations; all CLI traffic below is synthetic."""
import json
import os
import sys

import pytest

from freehand.hybrid import runtime as rt

SID = "218013a6-519c-41e4-9b04-ef0318e7f965"
OPUS = "claude-opus-5-5"
GEMINI = "gemini-4-neon"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX fixture")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_FAST_MODE", "0")
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "ultracode")
    settings = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"useG1Credits": false}', encoding="utf-8")
    monkeypatch.setattr(rt, "_local_policy_paths", lambda _: [])

    def run(provider, model, frames, *, version=None, **request):
        executable = tmp_path / provider
        executable.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
if sys.argv[1] == '--version':
    print({(version or ('2.1.338' if provider == 'claude' else '1.5.22'))!r})
elif sys.argv[1] == 'auth':
    print('{{"loggedIn":true,"authMethod":"claude.ai","apiProvider":"firstParty","subscriptionType":"pro"}}')
elif sys.argv[1] == 'usage':
    print('{{"groups":[{{"name":"fixture","remaining":1}}]}}')
else:
    sys.stdin.read()
    Path(os.environ["HOME"], "launch.json").write_text(json.dumps([sys.argv[1:], dict(os.environ)]))
    for item in json.loads({json.dumps(frames)!r}):
        if item.get("cwd") == "<actual>":
            item["cwd"] = os.getcwd()
        print(json.dumps(item), flush=True)
""", encoding="utf-8")
        executable.chmod(0o700)
        events = list(rt.run_external(provider, "plain fixture input", cwd=tmp_path, model=model,
                                      account_verified=True, overages_disabled=True, **request))
        launch = tmp_path / "launch.json"
        invocation = json.loads(launch.read_text(encoding="utf-8")) if launch.exists() else None
        if launch.exists():
            launch.unlink()
        return events, invocation

    return run


def _init(model=OPUS, **kwargs):
    return dict(type="system", subtype="init", model=model, session_id=SID, **kwargs)


def _result(**kwargs):
    return dict({"type": "result", "subtype": "success", "result": "result", "is_error": False, "session_id": SID},
                **kwargs)


def test_registry_capability_defaults_and_reasons_are_not_entitlements():
    rows = {row["runtime"]: row for row in rt.registry()}
    assert rows["claude"]["minimum_cli_version"] == "2.1.318"
    assert rows["agy"]["minimum_cli_version"] == "1.5.22"
    assert all(not row["fast"] and not row["verified"] for row in rows.values())
    assert rows["claude"]["fast_control"]["status"] == "budget_blocked"
    assert rows["agy"]["fast_control"]["status"] == "unsupported"
    assert rows["native"]["fast_control"]["status"] == "unverified"
    cap = rt.model_capability("claude", OPUS)
    assert cap["entitlement"] == "unverified" and cap["documented_default_effort"] == "medium"
    assert cap["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert rt.model_capability("claude", "claude-opus-4-6")["efforts"] == ["low", "medium", "high", "max"]
    assert rt.model_capability("claude", "claude-sonnet-5-5")["fast_control"]["status"] == "unsupported"
    assert rt.model_capability("agy", "gemini-4-carbon")["efforts"] == ["low", "medium", "high"]
    assert rt.model_capability("agy", GEMINI)["efforts"] == ["low", "medium", "high", "xhigh"]
    assert rt.model_capability("agy", "gemini-pro-orchestrator") is None
    assert rt.model_capability("native", "gpt-6.2-astra")["documented_default_effort"] is None


@pytest.mark.parametrize("runtime,model,option", [
    ("claude", OPUS, {"fast": True}), ("claude", OPUS, {"fast": 0}),
    ("agy", GEMINI, {"fast": True}), ("claude", "claude-opus-4-6", {"effort": "xhigh"}),
    ("claude", "claude-haiku-4-5-20251001", {"effort": "high"}),
    ("claude", "claude-unverified", {"effort": "max"}),
    ("claude", OPUS, {"effort": "ultracode"}), ("agy", "gemini-4-carbon", {"effort": "xhigh"}),
    ("agy", "gemini-4-neon-medium", {"effort": "high"}),
    ("agy", "gemini-pro-orchestrator-neon", {}),
])
def test_unsupported_or_conflicting_requested_controls_block_before_cli_run(cli, runtime, model, option):
    events, invoked = cli(runtime, model, [], **option)
    assert invoked is None and events[0]["kind"] == "blocked"


def test_claude_explicit_effort_and_fast_off_are_not_observed_by_default(cli):
    events, invocation = cli("claude", OPUS, [_init(), _result()], effort="high")
    args, env = invocation
    assert env["CLAUDE_CODE_DISABLE_FAST_MODE"] == "1" and "CLAUDE_CODE_EFFORT_LEVEL" not in env
    assert json.loads(args[args.index("--settings") + 1])["fastMode"] is False
    assert args[args.index("--effort") + 1] == "high"
    settings = [ev for ev in events if ev["kind"] == "settings"][-1]
    assert settings["requested_effort"] == "high" and settings["requested_fast"] is False
    assert settings["effective_model"] == OPUS and settings["effective_effort"] is None
    assert settings["effective_fast"] is None
    assert events[-1]["kind"] == "completed"


def test_observed_claude_effort_and_fast_state_vs_usage(cli):
    events, _ = cli("claude", OPUS, [_init(effort="high", fast_mode_state="off"),
                                   _result(usage={"input_tokens": 5, "speed": "standard"})], effort="high")
    init, last = (ev for ev in events if ev["kind"] == "settings")
    assert init["effort_source"] == "provider_init" and init["effective_effort"] == "high"
    assert init["effective_fast"] is False and init["fast_source"] == "provider_fast_mode_state"
    assert last["effective_fast"] is False and last["fast_source"] == "provider_usage_speed"
    assert all("speed" not in ev["raw"] for ev in events if ev["kind"] == "usage")


@pytest.mark.parametrize("bad,code", [
    (_init(fast_mode_state="on"), "budget"),
    (_init(fast_mode_state="cooldown"), "budget"),
    (_result(usage={"speed": "fast"}), "budget"),
    (_result(usage={"speed": "future-unknown-speed"}), "budget"),
    ({"type": "rate_limit_event", "session_id": SID, "rate_limit_info": {"overageEnabled": True}}, "budget"),
    ({"type": "rate_limit_event", "session_id": SID, "rate_limit_info": {"errorCode": "credits_required"}}, "quota"),
    ({"type": "system", "subtype": "model_refusal_fallback", "session_id": SID}, "unsupported"),
])
def test_acceleration_extra_credits_and_fallback_never_return_success(cli, bad, code):
    events, _ = cli("claude", OPUS, [bad, _result()])
    assert events[-1]["kind"] == "blocked" and events[-1]["code"] == code
    assert not any(row["kind"] == "completed" for row in events)


def test_reported_effort_cap_not_silently_accepted(cli):
    events, _ = cli("claude", OPUS, [_init(effort="medium"), _result()], effort="max")
    assert events[-1]["code"] == "unsupported"
    assert (events[-1]["requested_effort"], events[-1]["effective_effort"]) == ("max", "medium")


@pytest.mark.parametrize("returned,actual,kind", [
    (GEMINI, None, "completed"),
    (GEMINI + "-xhigh", "xhigh", "completed"),
    (GEMINI + "-medium", "medium", "blocked"),
    ("gemini-4-hydrogen-xhigh", None, "blocked"),
])
def test_google_matches_explicit_base_and_documented_effort_variant(cli, returned, actual, kind):
    frames = [{"event": "init", "conversation_id": SID, "init": {"model": returned}},
              {"event": "result", "conversation_id": SID, "result": {"status": "SUCCESS", "response": "result"}}]
    events, (args, _) = cli("agy", GEMINI, frames, effort="xhigh")
    assert args[args.index("--model") + 1] == GEMINI and args[args.index("--effort") + 1] == "xhigh"
    assert args[args.index("--mode") + 1] == "default"
    assert events[-1]["kind"] == kind
    if returned.startswith(GEMINI):
        row = next(ev for ev in events if ev["kind"] == ("settings" if kind == "completed" else "blocked"))
        assert row["effective_effort"] == actual
    else:
        assert events[-1]["effective_model"] == "gemini-4-hydrogen"


def test_old_cli_does_not_launch(cli):
    events, invoked = cli("claude", OPUS, [], version="2.1.317")
    assert events[-1]["kind"] == "blocked" and invoked is None


def test_text_mode_disables_official_builtin_agent_inventory_and_credits(cli):
    init = _init(cwd="<actual>", permissionMode="dontAsk", tools=[], mcp_servers=[], slash_commands=[],
                 skills=[], plugins=[], agents=[])
    limit = {"type": "rate_limit_event", "session_id": SID, "rate_limit_info": {"overageEnabled": True}}
    events, (_, env) = cli("claude", OPUS, [init, limit], proposal_only=True)
    assert env["CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS"] == "1"
    assert events[-1]["kind"] == "blocked" and events[-1]["code"] == "budget"
