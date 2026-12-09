"""The CLIs below are disposable local fixtures. None of these tests sign in or send provider traffic."""
import json
import os
import sys
from threading import Event
from time import monotonic

import pytest

from freehand.hybrid import runtime as rt


SID = "edfbc7bf-deae-44ed-b465-c9d02ccfad2a"
MODEL = "claude-opus-5-5"


def make_cli(home, name, body):
    exe = home / name
    exe.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n" + body, encoding="utf-8")
    exe.chmod(0o700)
    return exe


@pytest.fixture
def fake(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("Mac workbench subprocess fixtures require POSIX")
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "project"
    cwd.mkdir()
    monkeypatch.setenv("PATH", str(home))
    monkeypatch.setenv("HOME", str(home))
    return home, cwd


def claude(home, action, auth=None):
    auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"} if auth is None else auth
    make_cli(home, "claude", (
        "if '--version' in sys.argv:\n    print('2.1.320 (Claude Code)'); sys.exit()\n"
        f"if 'auth' in sys.argv:\n    print({json.dumps(auth)!r}); sys.exit()\n" + action))


def google(home, action, config=None, usage=None):
    d = home / ".gemini" / "antigravity-cli"
    d.mkdir(parents=True, exist_ok=True)
    cfg = {"useG1Credits": False} if config is None else config
    (d / "settings.json").write_text(json.dumps(cfg))
    raw = {"groups": [{"name": "Gemini Pro", "remaining": 72}]} if usage is None else usage
    make_cli(home, "agy", (
        "if '--version' in sys.argv:\n    print('agy version 1.5.22'); sys.exit()\n"
        f"if 'usage' in sys.argv:\n    print({json.dumps(raw)!r}); sys.exit()\n" + action))


def run(cwd, runtime="claude", prompt="hello", **kwargs):
    opts = {"model": MODEL if runtime == "claude" else "gemini-4-neon",
            "account_verified": True, "overages_disabled": True, "timeout": 4}
    opts.update(kwargs)
    return list(rt.run_external(runtime, prompt, cwd=cwd, **opts))


def result(text="answer", **kwargs):
    d = dict(type="result", subtype="success", is_error=False, session_id=SID, result=text)
    d.update(kwargs)
    return d


def emit(*rows):
    return "".join("print(" + repr(json.dumps(row)) + ", flush=True)\n" for row in rows)


def gresult(turn, counters):
    return {"event": "result", "result": {"status": "SUCCESS", "conversation_id": SID, "num_turns": turn,
                                          "response": "answer", "usage": counters}}


def test_registry_does_not_pretend_cli_or_auth_available(fake):
    _, cwd = fake
    assert {item["runtime"] for item in rt.registry()} == {"claude", "agy", "native"}
    assert all(item["verified"] is False for item in rt.registry())
    status = rt.probe("claude", cwd)
    assert not status["installed"] and not status["ready"] and status["quota"] is None


@pytest.mark.parametrize("bad", [
    {"account_verified": False}, {"account_verified": "true"}, {"overages_disabled": False}, {"fast": True},
    {"effort": "--flag"}, {"model": "-m"}, {"resume_id": "latest"}, {"resume_id": "../other/project"},
])
def test_block_before_launch(fake, bad):
    home, cwd = fake
    make_cli(home, "claude", "open('should-not-run', 'w').close()")
    events = run(cwd, **bad)
    assert len(events) == 1 and events[-1]["kind"] == "blocked" and not (cwd / "should-not-run").exists()


@pytest.mark.parametrize("auth", [
    {"loggedIn": False, "authMethod": "claude.ai"},
    {"loggedIn": True, "authMethod": "api_key"},
    {"loggedIn": True, "authMethod": "api_key_helper"},
    {"loggedIn": True, "authMethod": "oauth_token"},
    {"loggedIn": True, "authMethod": "third_party"},
    {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock"},
])
def test_auth_scope_is_verified_before_model(fake, auth):
    home, cwd = fake
    claude(home, "raise Exception('run should be blocked')", auth)
    events = run(cwd)
    assert len(events) == 1 and events[0]["kind"] == "blocked" and events[0]["code"] == "auth"


def test_claude_safe_invocation_and_real_process_pipe(fake, monkeypatch):
    home, cwd = fake
    monkeypatch.setenv("ANTHROPIC_API_KEY", "private-fixture-do-not-forward")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://wrong.invalid")
    rows = [
        {"type": "system", "subtype": "init", "session_id": SID, "model": MODEL, "permissionMode": "default"},
        {"type": "assistant", "uuid": "frame-1", "session_id": SID,
         "message": {"model": MODEL, "content": [{"type": "text", "text": "answer"}]}},
        result(usage={"input_tokens": 15, "output_tokens": 4}, total_cost_usd=123.45),
    ]
    action = ("open('call.json','w').write(json.dumps({'argv':sys.argv[1:],'prompt':sys.stdin.read(),"
              "'fast':os.getenv('CLAUDE_CODE_DISABLE_FAST_MODE'),'keys':[k for k in os.environ "
              "if k.startswith('ANTHROPIC')]}))\n" + emit(*rows))
    claude(home, action)
    prompt = "one\n--fast\n$(should-not-expand)"
    events = run(cwd, prompt=prompt, effort="high", resume_id=SID)
    call = json.loads((cwd / "call.json").read_text())
    assert call["prompt"].rstrip() == prompt and prompt not in call["argv"]
    assert call["argv"][call["argv"].index("--resume") + 1] == SID
    assert "--continue" not in call["argv"] and "--bare" not in call["argv"]
    assert not any("skip-permissions" in x for x in call["argv"])
    assert call["fast"] == "1" and not call["keys"] and '{"fastMode":false' in " ".join(call["argv"])
    assert events[-1] == {"kind": "completed", "text": "answer", "session_id": SID, "effective_model": MODEL}
    usage = next(e for e in events if e["kind"] == "usage")
    assert usage["delta"] is None and usage["raw"] == {"input_tokens": 15, "output_tokens": 4}
    assert "123.45" not in json.dumps(events)


def test_missing_resume_evidence_and_model_drift_cannot_complete(fake):
    home, cwd = fake
    claude(home, emit(result(session_id=None)))
    assert run(cwd, resume_id=SID)[-1]["kind"] == "failed"
    claude(home, emit(result(session_id="8a15e838-3d11-4fb9-9bac-bac1769cf115")))
    assert run(cwd, resume_id=SID)[-1]["kind"] == "failed"
    claude(home, emit({"type": "system", "subtype": "init", "session_id": SID, "model": "claude-sonnet-5-5"},
                      result()))
    assert run(cwd)[-1]["kind"] == "blocked"


@pytest.mark.parametrize("cfg", [
    {"useG1Credits": None}, {"useG1Credits": True}, {"useG1Credits": False, "modelProvider": "gemini"},
    {"useG1Credits": False, "gcp": {"project": "private"}}, {"useG1Credits": False, "customModelsConfig": {"test": 1}},
    {"useG1Credits": False, "toolPermission": "always-proceed"}, {"useG1Credits": False, "allowNonWorkspaceAccess": True},
])
def test_google_refuses_unverified_credit_fallback_or_key_billing(fake, cfg):
    home, cwd = fake
    google(home, "open('should-not-run','w').close()", config=cfg)
    assert run(cwd, "agy")[-1]["kind"] == "blocked"
    assert not (cwd / "should-not-run").exists()


def test_google_probes_status_without_forwarding_unrelated_metadata(fake):
    home, cwd = fake
    google(home, "", usage={"groups": [{"name": "group-1", "remaining": 0, "secret": "ignored"}]})
    probe = rt.probe("agy", cwd)
    assert probe["ready"] and probe["quota"] == {"groups": [{"name": "group-1", "remaining": 0}]}


def test_google_real_fixture_process_has_one_turn_no_replay(fake):
    home, cwd = fake
    action = ("open('in.json','w').write(sys.stdin.read())\n" + emit(
        {"event": "init", "conversation_id": SID, "init": {"model": "gemini-4-neon",
                                                            "permission_mode": "request-review"}},
        {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command", "state": "DONE",
                                                 "tool_info": {"parameters": {"CommandLine": "touch wrong"}}}},
        gresult(1, {"input_tokens": 9, "output_tokens": 5, "total_tokens": 14})))
    google(home, action)
    events = run(cwd, "agy", prompt="one\nsecond line")
    assert len((cwd / "in.json").read_text().splitlines()) == 1
    assert json.loads((cwd / "in.json").read_text())["message"]["content"] == "one\nsecond line"
    assert not (cwd / "wrong").exists()
    assert events[-1]["kind"] == "completed"
    assert next(e["delta"] for e in events if e["kind"] == "usage") == {
        "input_tokens": 9, "output_tokens": 5, "total_tokens": 14}


def test_official_google_cumulative_snapshots_and_synthetic_replay(fake):
    _, cwd = fake
    normal = rt.StreamNormalizer("agy", cwd)
    first = gresult(1, {"total_tokens": 30388, "cache_read_tokens": 0})
    second = gresult(2, {"total_tokens": 30670, "cache_read_tokens": 30214})
    step = {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "answer",
                                                    "usage": {"total_tokens": 282}}}
    events = sum([normal.feed(f) for f in [first, step, second, second, first]], [])
    usage = [e for e in events if e["kind"] == "usage"]
    assert len(usage) == 2 and sum(e["delta"]["total_tokens"] for e in usage) == 30670
    assert usage[1]["delta"] == {"total_tokens": 282, "cache_read_tokens": 30214}


def test_artifact_checks_committed_tool_result_local_path_and_dedup(fake):
    home, cwd = fake
    (cwd / "notes.md").write_text("actual")
    (home / "outside.txt").write_text("private")
    (cwd / "escaped").symlink_to(home / "outside.txt")
    norm = rt.StreamNormalizer("claude", cwd)
    for index, name in enumerate(["notes.md", "missing", "escaped", str(home / "outside.txt"), "notes.md"]):
        events = norm.feed({"type": "assistant", "message": {
            "content": [{"type": "tool_use", "id": str(index), "name": "Write", "input": {"file_path": name}}]}})
        assert len(events) == 1 and events[0]["kind"] == "tool"
        observed = norm.feed({"type": "user", "message": {
            "content": [{"type": "tool_result", "tool_use_id": str(index), "is_error": False}]}})
        assert [e["path"] for e in observed if e["kind"] == "artifact"] == (["notes.md"] if index == 0 else [])


@pytest.mark.parametrize("action,kind", [
    ("print('this is not JSON')", "failed"),
    ("print('{}')", "failed"),
    (emit(result()) + "sys.exit(4)", "failed"),
    (emit(result(is_error=True, errors=["rate_limited"])), "blocked"),
    (emit({"type": "system", "subtype": "init", "permissionMode": "bypassPermissions"}), "failed"),
])
def test_incomplete_malformed_and_error_exits_do_not_claim_success(fake, action, kind):
    home, cwd = fake
    claude(home, action)
    assert run(cwd)[-1]["kind"] == kind


def test_cancellation_interrupts_silent_child(fake):
    home, cwd = fake
    claude(home, "time.sleep(30)")
    cancelled = Event()
    gen = rt.run_external("claude", "hello", cwd=cwd, model=MODEL, account_verified=True,
                          overages_disabled=True, cancel=cancelled)
    assert next(gen)["kind"] == "started"
    start = monotonic()
    cancelled.set()
    assert list(gen)[-1]["kind"] == "cancelled"
    assert monotonic() - start < 3


def test_deadline_applies_even_if_child_never_writes_stdout(fake):
    home, cwd = fake
    claude(home, "time.sleep(30)")
    start = monotonic()
    assert run(cwd, timeout=0.1)[-1]["code"] == "timeout"
    assert monotonic() - start < 3
