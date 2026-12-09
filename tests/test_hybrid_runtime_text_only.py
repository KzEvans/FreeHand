"""Fake Claude CLI contracts; no account or network inference is used."""
import json
import os
from pathlib import Path
import sys

import pytest

from freehand.hybrid import runtime

MODEL = "claude-opus-5-5"
SID = "edfbc7bf-deae-44ed-b465-c9d02ccfad2a"
INIT = {"type": "system", "subtype": "init", "session_id": SID, "model": MODEL,
        "permissionMode": "dontAsk", "tools": [], "mcp_servers": [], "slash_commands": [],
        "skills": [], "plugins": [], "cwd": "<cwd>"}
ASSISTANT = {"type": "assistant", "session_id": SID,
             "message": {"model": MODEL, "content": [{"type": "text", "text": "fragment not released"}]}}
RESULT = {"type": "result", "subtype": "success", "session_id": SID, "is_error": False, "num_turns": 1,
          "stop_reason": "end_turn", "permission_denials": [], "result": "final text only",
          "usage": {"input_tokens": 7, "output_tokens": 2}}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX CLI fixture")
    home, work = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("PATH", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TMPDIR", str(work))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-be-forwarded")
    # Fixtures don't rely on whether the machine running tests is actually managed.
    monkeypatch.setattr(runtime, "_local_policy_paths", lambda _: [home / "endpoint-policy"])

    def install(*frames, account="pro", exit_code=0):
        cli = home / "claude"
        auth = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                "subscriptionType": account}
        cli.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
home = Path(os.environ['HOME'])
with (home / 'calls').open('a') as f:
    f.write(json.dumps(dict(argv=sys.argv[1:], cwd=os.getcwd())) + '\\n')
if '--version' in sys.argv:
    print('2.1.338 (Claude Code)')
    sys.exit(0)
if 'auth' in sys.argv:
    print({json.dumps(auth)!r})
    sys.exit(0)
data = {{'cwd': os.getcwd(), 'argv': sys.argv[1:], 'files': os.listdir('.'),
         'env': dict(os.environ), 'prompt': sys.stdin.read()}}
(home / 'launch.json').write_text(json.dumps(data))
for frame in json.loads({json.dumps(frames)!r}):
    if frame.get('cwd') == '<cwd>':
        frame['cwd'] = os.getcwd()
    print(json.dumps(frame), flush=True)
sys.exit({exit_code})
""", encoding="utf-8")
        cli.chmod(0o700)

    def run(prompt="draft a plan", **changes):
        kwargs = {"runtime": "claude", "cwd": work, "model": MODEL, "account_verified": True,
                  "overages_disabled": True, "proposal_only": True, "timeout": 3}
        return list(runtime.run_external(prompt=prompt, **(kwargs | changes)))

    return home, work, install, run


def test_only_terminal_answer_from_restricted_fresh_process(rig):
    home, work, install, run = rig
    (work / "CLAUDE.md").write_text("not part of the planner's input")
    install(INIT, ASSISTANT, RESULT)
    events = run("/desktop\n@CLAUDE.md\n!shell-like text")
    call = json.loads((home / "launch.json").read_text())
    assert Path(call["cwd"]) != work and call["files"] == [] and not Path(call["cwd"]).exists()
    assert all(json.loads(line)["cwd"] == call["cwd"] for line in (home / "calls").read_text().splitlines())
    assert call["prompt"] == "User request (text):\n\n/desktop\n@CLAUDE.md\n!shell-like text\n"
    args = call["argv"]
    for flag, value in (("--tools", ""), ("--disallowedTools", "*"), ("--setting-sources", ""),
                        ("--permission-mode", "dontAsk"), ("--max-turns", "1"),
                        ("--input-format", "text"), ("--system-prompt-snapshot", "off")):
        assert args[args.index(flag) + 1] == value
    assert json.loads(args[args.index("--mcp-config") + 1]) == {"mcpServers": {}}
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["disableAllHooks"] and settings["disableClaudeAiConnectors"]
    assert not settings["autoMemoryEnabled"] and settings["permissions"]["deny"] == ["*"]
    assert {"--safe-mode", "--restricted", "--strict-mcp-config", "--disable-slash-commands",
            "--no-session-persistence", "--no-chrome"} <= set(args)
    assert not any(flag in args for flag in ("--bare", "--resume", "--continue", "--add-dir",
                                           "--dangerously-skip-permissions", "--json-schema"))
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR", "TMPDIR"} & set(call["env"])
    for k in ("FILE_CHECKPOINTING", "FILE_MENTIONS", "GIT_INSTRUCTIONS", "NONESSENTIAL_TRAFFIC"):
        assert call["env"]["CLAUDE_CODE_DISABLE_" + k] == "1"
    assert [row["kind"] for row in events] == ["started", "settings", "usage", "completed"]
    assert events[-1] == {"kind": "completed", "text": RESULT["result"], "effective_model": MODEL,
                          "proposal_only": True}
    assert SID not in json.dumps(events) and "fragment not released" not in json.dumps(events)


@pytest.mark.parametrize("options", [
    {"runtime": "agy"}, {"runtime": "native"}, {"resume_id": SID}, {"proposal_only": "true"},
    {"account_verified": False}, {"fast": True}, {"overages_disabled": False},
])
def test_rejected_before_even_probing(rig, options):
    home, _, install, run = rig
    install(INIT, RESULT)
    assert run(**options)[-1]["kind"] == "blocked"
    assert not (home / "calls").exists()


@pytest.mark.parametrize("account", [None, "team", "enterprise", "unknown"])
def test_no_automatic_runs_on_unknown_or_managed_accounts(rig, account):
    home, _, install, run = rig
    install(INIT, RESULT, account=account)
    assert run()[-1]["code"] == "auth"
    assert not (home / "launch.json").exists()


def test_endpoint_policy_is_not_overridden_or_read(rig):
    home, _, install, run = rig
    install(INIT, RESULT)
    (home / "endpoint-policy").symlink_to(home / "unknown-or-inaccessible")
    assert run()[-1]["kind"] == "blocked"
    assert not (home / "calls").exists()


@pytest.mark.parametrize("field,value", [
    ("tools", ["Read"]), ("tools", None), ("mcp_servers", [{"name": "private", "status": "failed"}]),
    ("skills", ["private-skill"]), ("slash_commands", ["private-command"]),
    ("plugins", [{"name": "private-plugin"}]), ("permissionMode", "bypassPermissions"),
    ("agents", ["private-agent"]), ("fast_mode_state", "on"),
])
def test_cli_must_observe_empty_tool_and_extension_inventory(rig, field, value):
    _, _, install, run = rig
    install(INIT | {field: value}, RESULT)
    events = run()
    assert [row["kind"] for row in events] == ["started", "blocked"]
    assert events[-1]["code"] == "permission" and "private" not in json.dumps(events)


@pytest.mark.parametrize("extra", [
    {"type": "system", "subtype": "hook_started", "session_id": SID, "hook_name": "private-hook"},
    {"type": "tool_progress", "session_id": SID, "tool_name": "Read"},
    {"type": "tool_use_summary", "session_id": SID},
    {"type": "assistant", "session_id": SID, "message": {"content": [{"type": "tool_use", "name": "Write"}]}},
    {"type": "assistant", "session_id": SID,
     "message": {"content": [{"type": "server_tool_use", "name": "WebSearch"}]}},
    {"type": "stream_event", "session_id": SID,
     "event": {"type": "content_block_start", "content_block": {"type": "tool_use"}}},
    {"type": "user", "session_id": SID, "message": {"content": [{"type": "tool_result"}]}},
    {"type": "system", "session_id": SID, "subtype": "permission_denied"},
    {"type": "system", "session_id": SID, "subtype": "new_unknown_event"},
])
def test_discard_even_a_successful_terminal_result_if_later_tool_evidence_arrives(rig, extra):
    _, _, install, run = rig
    install(INIT, RESULT, extra)
    events = run()
    assert events[-1]["code"] == "permission"
    assert not any(k in json.dumps(events) for k in ("final text only", "private-hook", '"kind": "completed"'))


@pytest.mark.parametrize("changes", [
    {"permission_denials": [{"tool_name": "Bash"}]}, {"local_command": "mcp"},
    {"deferred_tool_use": {"name": "Write", "input": {}}}, {"num_turns": 2},
    {"stop_reason": "max_tokens"}, {"result": " "}, {"session_id": None},
    {"modelUsage": {"claude-sonnet-5-5": {"inputTokens": 1}}},
    {"usage": {"server_tool_use": {"web_search_requests": 1}}},
])
def test_no_partial_or_tool_related_terminal_answer(rig, changes):
    _, _, install, run = rig
    install(INIT, ASSISTANT, RESULT | changes)
    assert run()[-1]["code"] == "permission"


def test_result_needs_init_model_match_and_clean_exit(rig):
    _, _, install, run = rig
    install(RESULT)
    assert run()[-1]["code"] == "permission"
    install(INIT, ASSISTANT | {"message": {"model": "claude-surprise", "content": []}}, RESULT)
    assert run()[-1]["code"] == "unsupported"
    install(INIT, RESULT, exit_code=2)
    assert run()[-1]["kind"] == "failed"
