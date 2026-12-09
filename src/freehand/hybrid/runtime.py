"""Official CLI bridges for the opt-in workbench, above (not inside) FreeHand's model loop.

Observation only: tool events never cause a second execution. No probing calls a model.
The local operator, not a prompt, supplies the independently verified account/overage facts.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from threading import Event
from typing import Iterator

DEFAULTS = {"native": None, "claude": "claude-opus-5-5", "agy": "gemini-4-neon"}
EFFORTS = {"claude": ("low", "medium", "high", "xhigh", "max"), "agy": ("low", "medium", "high", "xhigh")}
MINIMUM = {"claude": (2, 1, 318), "agy": (1, 5, 22)}
MAX_FRAME = 2 * 1024 * 1024
MAX_OUTPUT = 24 * 1024 * 1024
_USAGE_KEYS = ("input_tokens", "output_tokens", "thinking_tokens", "total_tokens",
               "cache_read_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_VERSION = re.compile(r"\b(\d+)\.(\d+)\.(\d+)\b")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_TEXT_PROMPT = (
    "You are a text-only collaborator. Answer the request using only the text supplied. "
    "Do not take actions, access external resources, or claim to have done so. "
    "State which evidence or verification is still missing."
)
_TEXT_SETTINGS = {
    "fastMode": False, "disableAllHooks": True, "autoMemoryEnabled": False,
    "disableClaudeAiConnectors": True, "syncClaudeAiPlugins": False, "syncClaudeAiSkills": False,
    "permissions": {"deny": ["*"]},
}


def registry() -> list[dict]:
    """Static control descriptors, not a claim that an account or entitlement is available."""
    names = {"native": "FreeHand Native", "claude": "Claude Code", "agy": "Antigravity CLI"}
    plans = {"native": "ChatGPT Business", "claude": "Claude Pro", "agy": "Google AI Pro"}
    return [{"id": key, "runtime": key, "name": names[key], "account": plans[key], "default_model": model,
             "efforts": list(EFFORTS.get(key, ())), "fast": False, "verified": False,
             "billing": "subscription_only"} for key, model in DEFAULTS.items()]


def _child_env(runtime, proposal_only=False):
    # Do not pass API keys, relay URLs, provider overrides, auth helpers or unrelated secrets.
    allow = ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME")
    env = {k: os.environ[k] for k in allow if k in os.environ}
    # Never search the requested project or a relative PATH component for a CLI binary.
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", os.defpath).split(os.pathsep) if os.path.isabs(p))
    if runtime == "claude":
        env.update(CLAUDE_CODE_DISABLE_FAST_MODE="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        if proposal_only:
            env.pop("TMPDIR", None)
            env.update(CLAUDE_CODE_SAFE_MODE="1", CLAUDE_CODE_DISABLE_FILE_CHECKPOINTING="1",
                       CLAUDE_CODE_DISABLE_FILE_MENTIONS="1",
                       CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS="1", CLAUDE_CODE_DISABLE_TERMINAL_TITLE="1",
                       CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL="1",
                       CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK="1", CLAUDE_CODE_DISABLE_SHELL_HEAD_START="1",
                       ENABLE_CLAUDEAI_MCP_SERVERS="false")
    return env


def _query(argv, cwd, env):
    """Keep helper stderr/auth JSON private; expose only the allowlisted fields in probe()."""
    try:
        p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode or len(p.stdout) > MAX_FRAME:
        return None
    return p.stdout.decode("utf-8", errors="replace").strip()


def _object(text):
    try:
        return json.loads(text) if text is not None else None
    except (ValueError, RecursionError):
        return None


def _google_settings(env):
    file = Path(env.get("HOME", "/nonexistent")) / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        with file.open("rb") as handle:
            data = handle.read(MAX_FRAME + 1)
        if len(data) > MAX_FRAME:
            return None
        cfg = _object(data)
    except (OSError, UnicodeError):
        return None
    return cfg if isinstance(cfg, dict) else None


def _quota_fields(value, depth=0):
    # Do not forward unknown CLI fields that might contain account identifiers/credentials.
    if depth > 8:
        return None
    names = {"groups", "quotas", "quota", "limits", "modelGroups", "model_groups", "modelGroup",
             "model_group", "group", "name", "label", "limit", "limit_type", "limitType", "displayName",
             "display_name", "remaining", "remaining_fraction", "remainingFraction", "remaining_percent",
             "remainingPercent", "remainingPercentage", "remainingCount", "remaining_count", "reset_time",
             "resetTime", "resets_at", "reset_at", "resetAt", "unit", "window", "model", "models"}
    if isinstance(value, list):
        return [v for item in value[:128] if (v := _quota_fields(item, depth + 1)) is not None]
    if isinstance(value, dict):
        return {k: v for k, item in value.items() if k in names and (v := _quota_fields(item, depth + 1)) is not None}
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return value[:150] if isinstance(value, str) else value
    return None


def probe(runtime: str, cwd: Path | str) -> dict:
    """Read only local CLI version/auth status or subscription quota; no login, model or config edit."""
    if runtime not in DEFAULTS:
        raise ValueError("unknown runtime")
    env = _child_env(runtime)
    exe = shutil.which(runtime, path=env["PATH"]) if runtime != "native" else None
    return _probe(runtime, cwd, env, exe)


def _probe(runtime, cwd, env, exe):
    result = {"runtime": runtime, "installed": False, "version": None, "auth": "unknown",
              "quota": None, "overages": "unknown", "observed_at": time.time(), "ready": False}
    if runtime == "native":
        return dict(result, installed=True, reason="Native subscription authentication is checked by its own runner")
    if not exe:
        return dict(result, reason="Official CLI not installed")
    cwd = Path(cwd).resolve(strict=True)
    version = _VERSION.search(_query([exe, "--version"], cwd, env) or "")
    result.update(installed=True, version=version.group(0) if version else None)
    if not version or tuple(map(int, version.groups())) < MINIMUM[runtime]:
        return dict(result, reason="Unsupported or unverified CLI version")
    if runtime == "claude":
        # CLI reports authMethod:none/claude.ai/oauth_token/api_key/api_key_helper/third_party.
        # Do not accept OAuth tokens with unknown billing scope or blindly trust subscriptionType.
        data = _object(_query([exe, "auth", "status"], cwd, env))
        if not isinstance(data, dict) or data.get("loggedIn") is not True or data.get("authMethod") != "claude.ai":
            return dict(result, reason="No verified Claude subscription login")
        if data.get("apiProvider") not in (None, "firstParty"):
            return dict(result, reason="Third-party Claude provider rejected")
        # Only individually subscribed accounts are eligible for restricted unattended jobs:
        # Team/Enterprise can receive server-managed hooks, which outrank --settings and safe mode.
        individual = data.get("apiProvider") == "firstParty" and data.get("subscriptionType") in ("pro", "max")
        return dict(result, auth="subscription", ready=True, individual_subscription=individual,
                    reason="Confirm account scope and no-credit policy")
    cfg = _google_settings(env)
    if (cfg is None or cfg.get("modelProvider", "") != "" or cfg.get("gcp")
            or cfg.get("customModelsConfig")):
        return dict(result, reason="Explicit local Google subscription configuration required", code="auth")
    if cfg.get("toolPermission") == "always-proceed" or cfg.get("allowNonWorkspaceAccess") is True:
        return dict(result, reason="Unrestricted tool or workspace permissions are not allowed", code="permission")
    # Google ships false by default, but don't claim that an absent/unreadable policy is verified.
    if cfg.get("useG1Credits") is not False:
        return dict(result, overages="on" if cfg.get("useG1Credits") is True else "unknown",
                    reason="Set Use AI Credits off explicitly before using this adapter", code="budget")
    result["overages"] = "local_off"
    data = _object(_query([exe, "usage", "--json"], cwd, env))
    # This command is documented as unsupported for API-key login. Require a real non-error response.
    if not isinstance(data, (dict, list)) or not data or (isinstance(data, dict) and
            (data.get("error") or data.get("is_error") or str(data.get("status", "")).upper() in ("ERROR", "FAILED"))):
        return dict(result, reason="Subscription quota probe unavailable")
    return dict(result, auth="subscription", quota=_quota_fields(data) or None, ready=True,
                reason="Confirm account scope and AI Credit Overages = Never")


def _event(kind, **data):
    return {"kind": kind, **data}


def _problem(kind, reason):
    return _event("blocked" if kind in {"auth", "budget", "quota", "permission", "unsupported"} else "failed",
                  code=kind, reason=reason)


def _category(value):
    code = str(value).lower()
    for word, key in (("rate_limit", "quota"), ("rate limit", "quota"), ("429", "quota"), ("quota", "quota"),
                      ("auth", "auth"), ("401", "auth"), ("permission", "permission"), ("403", "permission"),
                      ("network", "network"), ("timeout", "network"), ("overload", "network")):
        if word in code:
            return key
    return "runtime"


def _session(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = str(uuid.UUID(value))
    except ValueError:
        return None
    return parsed if parsed == value.lower() else None


def _plan(runtime, model, effort, fast, resume_id, proposal_only=False):
    if type(proposal_only) is not bool:
        raise ValueError("Text-only mode must be an explicit boolean")
    if proposal_only and (runtime != "claude" or resume_id is not None):
        raise ValueError("Text-only mode requires Claude and cannot resume any session")
    if runtime not in ("claude", "agy"):
        raise ValueError("Use the native runner for FreeHand tasks")
    if fast:
        raise ValueError("Fast is not permitted by the subscription-only policy")
    if not isinstance(model, str) or not _MODEL.fullmatch(model):
        raise ValueError("Supply an explicit supported provider model ID")
    if runtime == "claude" and not model.startswith("claude-"):
        raise ValueError("Only named first-party Claude models are permitted")
    if runtime == "agy" and not model.startswith("gemini-"):
        raise ValueError("Choose a standalone first-party Gemini model")
    if effort is not None and effort not in EFFORTS[runtime]:
        raise ValueError("This reasoning level is not supported by the adapter")
    if resume_id is not None and not _session(resume_id):
        raise ValueError("Resume requires the exact stored backend session UUID")
    if runtime == "claude":
        argv = ["--print", "--output-format", "stream-json", "--verbose", "--disable-slash-commands",
                "--strict-mcp-config", "--setting-sources", "", "--model", model]
        if proposal_only:
            # --bare deliberately isn't used: it does not read the subscribed user's OAuth login.
            # https://code.claude.com/docs/en/cli-reference
            argv.extend(["--safe-mode", "--restricted", "--input-format", "text", "--tools", "", "--disallowedTools", "*",
                         "--mcp-config", '{"mcpServers":{}}', "--permission-mode", "dontAsk", "--no-chrome",
                         "--no-session-persistence", "--system-prompt-snapshot", "off",
                         "--system-prompt", _TEXT_PROMPT, "--max-turns", "1", "--settings",
                         json.dumps(_TEXT_SETTINGS, separators=(",", ":"))])
        else:
            argv.extend(["--permission-mode", "default", "--settings", '{"fastMode":false,"disableAllHooks":true}'])
        if resume_id:
            argv.extend(["--resume", resume_id])
    else:
        argv = ["--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands",
                "--sandbox", "--model", model]
        if resume_id:
            argv.extend(["--conversation", resume_id])
    if effort is not None:
        argv.extend(["--effort", effort])
    return argv


def _local_policy_paths(home: Path):
    """Check known endpoint management sources by presence alone; never read stored auth/policy data."""
    # https://code.claude.com/docs/en/managed-settings#where-each-mechanism-stores-the-policy
    if not home.is_absolute():
        raise ValueError("Cannot verify home for text-only mode")
    paths = [home / ".claude" / "remote-settings.json"]
    if sys.platform == "darwin":
        import pwd

        user = pwd.getpwuid(os.getuid()).pw_name
        domain = "com.anthropic.claudecode.plist"
        prefs = Path("/Library/Managed Preferences")
        paths.extend([prefs / domain, prefs / user / domain, Path("/Library/Preferences") / domain,
                      home / "Library" / "Preferences" / domain])
        system = Path("/Library/Application Support/ClaudeCode")
    elif sys.platform.startswith("linux"):
        system = Path("/etc/claude-code")
    else:
        raise ValueError("Unknown endpoint management layout for text-only mode")
    return [*paths, *(system / name for name in ("managed-settings.json", "managed-settings.d", "managed-mcp.json"))]


def _check_local_text_policy(env):
    # Managed hooks run even in safe mode. Do not try to override an organization policy.
    for path in _local_policy_paths(Path(env.get("HOME", ""))):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise ValueError("Text-only mode unavailable with Claude managed settings on this device")


class StreamNormalizer:
    """One invocation. Result snapshots alone are the ledger source; step usage is not added again."""

    def __init__(self, runtime, cwd, resume_id=None):
        self.runtime = runtime
        self.cwd = Path(cwd).resolve()
        self.session = resume_id
        self.resumed = bool(resume_id)
        self.session_echoed = False
        self.effective_model = None
        self.terminal = None
        self.last_turn = 0
        self.last_usage = {}
        self.writes = {}
        self.artifacts = set()
        self.seen_assistant = set()

    def _file(self, name):
        if not isinstance(name, str) or not name:
            return []
        try:
            f = (self.cwd / name).resolve(strict=True)
            rel = str(f.relative_to(self.cwd))
            if not f.is_file() or rel in self.artifacts:
                return []
        except (OSError, RuntimeError, ValueError):
            return []
        self.artifacts.add(rel)
        return [_event("artifact", path=rel, source="provider_write_observed")]

    def _usage(self, raw, turn):
        if not isinstance(raw, dict):
            return []
        numbers = {k: raw[k] for k in _USAGE_KEYS if type(raw.get(k)) is int and raw[k] >= 0}
        if not numbers:
            return []
        # A resumed provider's first total might include old turns. Keep the snapshot, do not charge it again.
        known = bool(self.last_turn) or not self.resumed
        delta = {k: n - self.last_usage[k] if k in self.last_usage else n for k, n in numbers.items()
                 if known and ((k in self.last_usage and n >= self.last_usage[k]) or not self.last_turn)}
        self.last_usage = numbers
        return [_event("usage", raw=numbers, delta=delta or None, cumulative=True, scope="invocation", turn=turn)]

    def feed(self, raw) -> list[dict]:
        if not isinstance(raw, dict):
            raise ValueError("Invalid provider frame")
        google = self.runtime == "agy"
        tag = raw.get("event") if google else raw.get("type")
        body = raw.get(tag) if google and isinstance(tag, str) else raw
        if not isinstance(body, dict):
            return []
        out = []
        sid = _session((raw.get("conversation_id") or body.get("conversation_id")) if google else raw.get("session_id"))
        if sid and self.session and sid != self.session:
            raise ValueError("Backend returned a different conversation; not attached")
        if sid:
            self.session_echoed = True
        if sid and self.session is None:
            self.session = sid
            out.append(_event("session", session_id=sid))
        if tag == "init" or (tag == "system" and raw.get("subtype") == "init"):
            policy = body.get("permission_mode", body.get("permissionMode"))
            if policy in ("always-proceed", "bypassPermissions"):
                raise ValueError("Unsafe effective provider permission mode")
            model = body.get("model")
            if isinstance(model, str):
                self.effective_model = model[:128]
            out.append(_event("settings", effective_model=self.effective_model, effective_effort=None,
                              permission_mode=policy, session_id=self.session))
        elif google and tag == "step_update":
            if body.get("step_type") == "agent_response" and isinstance(body.get("text_delta"), str):
                out.append(_event("output", text=body["text_delta"]))
            elif body.get("step_type") == "tool":
                tool = body.get("tool_name", "")
                out.append(_event("tool", name=str(tool)[:128], state=str(body.get("state", "")).lower(),
                                  step=body.get("step_index")))
                info = body.get("tool_info")
                if isinstance(info, dict) and body.get("state") == "DONE" and not info.get("error"):
                    args = info.get("parameters", {})
                    if tool in ("write_to_file", "replace_file_content", "multi_replace_file_content"):
                        out.extend(self._file(args.get("TargetFile")) if isinstance(args, dict) else [])
        elif not google and tag == "assistant":
            msg = body.get("message")
            if not isinstance(msg, dict):
                return out
            # Stream-json can emit multiple wrappers per assistant message, including distinct content blocks.
            envelope = body.get("uuid")
            if isinstance(envelope, str):
                if envelope in self.seen_assistant:
                    return out
                self.seen_assistant.add(envelope)
            model = msg.get("model")
            if isinstance(model, str):
                self.effective_model = model[:128]
            for block in msg.get("content", []) if isinstance(msg.get("content"), list) else ():
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    out.append(_event("output", text=block["text"]))
                elif block.get("type") == "tool_use":
                    out.append(_event("tool", name=str(block.get("name", ""))[:128], state="requested",
                                      tool_id=block.get("id")))
                    args = block.get("input", {})
                    if (block.get("name") in ("Write", "Edit") and isinstance(args, dict)
                            and isinstance(block.get("id"), str)):
                        self.writes[block["id"]] = args.get("file_path")
        elif not google and tag == "user":
            msg = body.get("message", {})
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                return out
            for block in msg["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    key = block.get("tool_use_id")
                    name = self.writes.pop(key, None) if isinstance(key, str) else None
                    out.append(_event("tool", state="done", tool_id=key, is_error=bool(block.get("is_error"))))
                    if not block.get("is_error"):
                        out.extend(self._file(name))
        elif tag == "result":
            turn = body.get("num_turns", 1)
            if type(turn) is not int or turn < 0 or (self.terminal is not None and turn <= self.last_turn):
                return out
            out.extend(self._usage(body.get("usage"), turn))
            self.last_turn = turn
            ok = (body.get("status") == "SUCCESS" if google else
                  body.get("subtype") == "success" and body.get("is_error") is False)
            output = body.get("response" if google else "result")
            if ok and self.resumed and not self.session_echoed:
                raise ValueError("No matching backend session evidence on explicit resume")
            if ok and isinstance(output, str):
                self.terminal = _event("completed", text=output, session_id=self.session,
                                       effective_model=self.effective_model)
            else:
                err = body.get("error", body.get("errors", body.get("subtype", "")))
                self.terminal = _problem(_category(err), "Provider reported a non-success result")
        return out


class _TextModeViolation(ValueError):
    """Provider stream did not establish the text-only contract."""


class _TextOnlyClaude(StreamNormalizer):
    _INIT_EMPTY = ("tools", "mcp_servers", "slash_commands", "skills", "plugins")
    _EXTENSIONS = ("terminal_slash_commands", "agents", "plugin_errors")

    def __init__(self, cwd):
        super().__init__("claude", cwd)
        self.init_seen = False
        self.result_seen = False

    @staticmethod
    def _check_no_server_tools(body):
        usage = body.get("usage")
        if isinstance(usage, dict):
            server_uses = usage.get("server_tool_use")
            if server_uses is not None and (not isinstance(server_uses, dict) or
                    any(type(v) is not int or v != 0 for v in server_uses.values())):
                raise _TextModeViolation

    def feed(self, raw):
        # We never request partial/provider extension messages. Reject unknown frame types instead
        # of interpreting them as text or allowing an unknown tool, hook or subprocess event.
        tag, subtype = raw.get("type"), raw.get("subtype")
        if raw.get("parent_tool_use_id") is not None or raw.get("agent_id") is not None:
            raise _TextModeViolation
        if raw.get("fast_mode_state") not in (None, "off", "disabled"):
            raise _TextModeViolation
        sid = _session(raw.get("session_id"))
        if self.init_seen and sid != self.session:
            raise _TextModeViolation
        if tag == "system" and subtype == "init":
            if (self.init_seen or self.result_seen or not sid or raw.get("cwd") != str(self.cwd)
                    or raw.get("permissionMode") != "dontAsk" or not isinstance(raw.get("model"), str)
                    or any(raw.get(k) != [] for k in self._INIT_EMPTY)
                    or any(raw.get(k, []) != [] for k in self._EXTENSIONS)):
                raise _TextModeViolation
            self.init_seen = True
        elif tag == "assistant":
            msg = raw.get("message")
            if not self.init_seen or self.result_seen or not isinstance(msg, dict):
                raise _TextModeViolation
            content = msg.get("content")
            if not isinstance(content, list) or any(
                not isinstance(block, dict) or block.get("type") not in ("text", "thinking", "redacted_thinking")
                for block in content
            ) or msg.get("stop_reason") in ("tool_use", "pause_turn"):
                raise _TextModeViolation
            self._check_no_server_tools(msg)
        elif tag == "result":
            if self.result_seen or raw.get("permission_denials", []) != [] or any(
                raw.get(k) is not None for k in ("local_command", "deferred_tool_use", "structured_output", "resume_reason")
            ):
                raise _TextModeViolation
            self._check_no_server_tools(raw)
            self.result_seen = True
            if subtype == "success" and raw.get("is_error") is False:
                text = raw.get("result")
                model_usage = raw.get("modelUsage", {})
                if (not self.init_seen or type(raw.get("num_turns")) is not int or raw["num_turns"] != 1
                        or raw.get("stop_reason") != "end_turn" or not isinstance(text, str) or not text.strip()
                        or not isinstance(model_usage, dict) or set(model_usage) - {self.effective_model}):
                    raise _TextModeViolation
        elif tag == "rate_limit_event" or tag == "system" and subtype in ("api_retry", "status"):
            return []
        else:
            raise _TextModeViolation
        events = super().feed(raw)
        # Do not expose assistant fragments, session IDs or provider internal metadata. Only the
        # final result text can be used, after _stream also checks process exit and the whole stream.
        if self.terminal and self.terminal["kind"] == "completed":
            self.terminal.pop("session_id", None)
            self.terminal["proposal_only"] = True
        return [{k: v for k, v in e.items() if k != "session_id"} for e in events if e["kind"] in ("settings", "usage")]


def _interrupt(proc):
    # A descendant may still have the pipe open after the CLI exited; signal the *owned* process group.
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=1)


def _stream(proc, data, normalizer, model, cancel, deadline):
    """POSIX readiness polling handles silent CLIs, partial lines and blocked stdin without polling a model."""
    buf = bytearray()
    stderr = bytearray()
    total = offset = 0
    with selectors.DefaultSelector() as sel:
        for pipe, mask in ((proc.stdin, selectors.EVENT_WRITE), (proc.stdout, selectors.EVENT_READ),
                           (proc.stderr, selectors.EVENT_READ)):
            os.set_blocking(pipe.fileno(), False)
            sel.register(pipe, mask)
        while sel.get_map():
            if cancel is not None and cancel.is_set():
                _interrupt(proc)
                yield _event("cancelled", reason="Stopped locally; review any earlier external side effects")
                return
            if time.monotonic() >= deadline:
                _interrupt(proc)
                yield _problem("timeout", "Provider timed out; review any earlier external side effects")
                return
            for key, _ in sel.select(timeout=0.1):
                file = key.fileobj
                if file is proc.stdin:
                    try:
                        offset += os.write(file.fileno(), data[offset:offset + 8192])
                    except BrokenPipeError:
                        offset = len(data)
                    if offset >= len(data):
                        sel.unregister(file)
                        file.close()
                    continue
                block = os.read(file.fileno(), 65536)
                if not block:
                    sel.unregister(file)
                    if file is not proc.stdout or not buf:
                        continue
                    block = b"\n"
                if file is proc.stderr:
                    # Stderr can include credentials, prompts and tool output. Never surface or persist it.
                    if len(stderr) < 8192:
                        stderr.extend(block[:8192 - len(stderr)])
                    continue
                total += len(block)
                if total > MAX_OUTPUT:
                    raise ValueError("Provider output exceeded the safe stream limit")
                buf.extend(block)
                while True:
                    end = buf.find(b"\n")
                    if end < 0:
                        if len(buf) > MAX_FRAME:
                            raise ValueError("Provider event too large")
                        break
                    if end > MAX_FRAME:
                        raise ValueError("Provider event too large")
                    line = bytes(buf[:end])
                    del buf[:end + 1]
                    if not line.strip():
                        continue
                    obj = _object(line)
                    if not isinstance(obj, dict):
                        raise ValueError("Invalid provider JSON; no verified result")
                    events = normalizer.feed(obj)
                    # Check even on a frame without display events (e.g. restricted assistant text).
                    if normalizer.effective_model and normalizer.effective_model != model:
                        _interrupt(proc)
                        yield _problem("unsupported", "Backend reported a different model; check availability")
                        return
                    for ev in events:
                        yield ev
        # Some CLIs close stdout before exiting. Timeouts/cancel still apply after the last frame.
        while proc.poll() is None:
            if cancel is not None and cancel.wait(0.05):
                _interrupt(proc)
                yield _event("cancelled", reason="Stopped before provider exit")
                return
            if time.monotonic() >= deadline:
                _interrupt(proc)
                yield _problem("timeout", "Provider did not exit after closing output")
                return
            if cancel is None:
                time.sleep(0.05)
    if proc.returncode != 0:
        term = normalizer.terminal
        if term is not None and term["kind"] != "completed":
            yield term
        else:
            yield _problem(_category(stderr.decode(errors="ignore")), "Provider CLI exited unsuccessfully")
    elif normalizer.terminal is None:
        yield _problem("incomplete", "Provider exited without a terminal result")
    else:
        yield normalizer.terminal


def run_external(runtime: str, prompt: str, *, cwd: Path | str, model: str, account_verified: bool = False,
                 overages_disabled: bool = False, effort: str | None = None, fast: bool = False,
                 resume_id: str | None = None, cancel: Event | None = None, timeout: float = 600,
                 proposal_only: bool = False) -> Iterator[dict]:
    """Run one foreground turn in an assigned local project. A terminal event is *not* end-to-end acceptance.

    account_verified and overages_disabled describe a trusted, local operator's confirmation for this account.
    They are mandatory in addition to the read-only CLI checks. Never infer or enable them from model output.
    Fresh CLI probes deliberately precede inference. Pass an explicit session ID to resume; never "latest".
    With proposal_only=True, run one non-resumable text-only Claude turn in a fresh empty directory.
    Use only the completed event's text as untrusted prose, never as tool calls. This mode restricts the
    official CLI's capabilities, not the operating-system privileges of a malicious local installation.
    """
    if os.name != "posix":
        yield _problem("unsupported", "Hybrid runners currently require macOS or POSIX")
        return
    if account_verified is not True or overages_disabled is not True:
        yield _problem("budget", "Confirm this subscription account and disable extra-credit usage before running")
        return
    try:
        valid_prompt = isinstance(prompt, str) and prompt.strip() and len(prompt.encode("utf-8")) <= MAX_FRAME
    except UnicodeError:
        valid_prompt = False
    if not valid_prompt:
        yield _problem("input", "Expected a nonempty prompt at most 2 MiB")
        return
    if cancel is not None and cancel.is_set():
        yield _event("cancelled", reason="Stopped before launch")
        return
    with contextlib.ExitStack() as stack:
        try:
            args = _plan(runtime, model, effort, fast, resume_id, proposal_only)
            cwd = Path(cwd).resolve(strict=True)
            if not cwd.is_dir() or not 0 < timeout <= 86_400:
                raise ValueError("Invalid workspace or timeout")
            env = _child_env(runtime, proposal_only)
            if proposal_only:
                _check_local_text_policy(env)
                # No project-config discovery; don't honor a TMPDIR that could point into the repo.
                cwd = Path(stack.enter_context(tempfile.TemporaryDirectory(
                    prefix="freehand-claude-text-", dir="/tmp"))).resolve()
            exe = shutil.which(runtime, path=env["PATH"])
            if exe:
                exe = str(Path(exe).resolve(strict=True))  # the same binary for probe and invocation
            state = _probe(runtime, cwd, env, exe)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            yield _problem("unsupported", str(exc) if isinstance(exc, ValueError) else
                           "Could not verify the official runtime or local configuration")
            return
        if not state["ready"]:
            code = state.get("code", "auth" if state["auth"] == "unknown" else "budget")
            yield _problem(code if state["installed"] else "unsupported", state["reason"])
            return
        if proposal_only and not state.get("individual_subscription"):
            yield _problem("auth", "Text-only mode requires an observable, personal Claude Pro or Max login")
            return
        if cancel is not None and cancel.is_set():
            yield _event("cancelled", reason="Stopped before launch")
            return
        # Prompts travel on stdin, not in ps output. Never give a proposal command-shaped first line.
        if proposal_only:
            body = "User request (text):\n\n" + prompt
        elif runtime == "agy":
            body = json.dumps({"event": "user", "message": {"content": prompt}})
        else:
            body = prompt
        try:
            proc = subprocess.Popen([exe, *args], cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True, bufsize=0)
        except OSError:
            yield _problem("launch", "Official CLI could not start")
            return
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            stack.callback(pipe.close)
        stack.callback(_interrupt, proc)
        mode = {"proposal_only": True} if proposal_only else {}
        yield _event("started", runtime=runtime, version=state["version"], requested_model=model,
                     requested_effort=effort, requested_fast=False, session_id=resume_id, **mode)
        try:
            normalizer = _TextOnlyClaude(cwd) if proposal_only else StreamNormalizer(runtime, cwd, resume_id)
            yield from _stream(proc, (body + "\n").encode(), normalizer, model, cancel, time.monotonic() + timeout)
        except _TextModeViolation:
            _interrupt(proc)
            yield _problem("permission", "Text-only mode rejected an unexpected provider event or capability")
        except (OSError, ValueError):
            # Never echo a raw provider frame on parse failure.
            _interrupt(proc)
            yield _problem("protocol", "Unusable provider stream; verify the session before retrying")
