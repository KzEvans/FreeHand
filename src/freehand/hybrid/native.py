"""Native runs and an independent, one-request ChatGPT subscription text worker."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from typing import Iterator

from freehand.hybrid.runtime import MAX_FRAME, MAX_OUTPUT, _interrupt, _problem, _stream, model_capability
from freehand.runtime import auth, providers

_ORIGIN = "https://api.openai.com/v1"
_ISSUER = "https://auth.openai.com"
_BINDING = re.compile(r"siwc:[0-9a-f]{64}\Z")
_JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\Z")
_SNAPSHOT = re.compile(r"-\d{4}-\d{2}-\d{2}\Z")
_MAX_TEXT = 128 * 1024
_PLAN_ONLY = "--verified-subscription-no-credits"
_TEXT_SYSTEM = (
    "Answer from the text you were given. You have no tools. Do not claim to read files, visit websites, "
    "run code, send messages, or perform actions. Mark information you cannot verify."
)
_SSE_TEXT = {
    "response.output_text.delta", "response.output_text.done",
    "response.reasoning_text.delta", "response.reasoning_text.done",
    "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done",
    "response.reasoning_summary_part.added", "response.reasoning_summary_part.done",
}


class _NativeProblem(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _request_body(prompt: str, model: str, effort: str | None) -> dict:
    if not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt or len(prompt.encode()) > MAX_FRAME:
        raise _NativeProblem("input", "Text-only jobs require supplied plain text at most 2 MiB")
    cap = model_capability("native", model) if isinstance(model, str) else None
    if cap is None or effort not in cap["efforts"]:
        raise _NativeProblem("unsupported", "Choose an explicit supported Native model and reasoning effort")
    # First-party Sign in with ChatGPT uses the eligible Responses API, not a ChatGPT private endpoint.
    # https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations
    return {"model": model, "input": [{"role": "user", "content": prompt}], "instructions": _TEXT_SYSTEM,
            "reasoning": {"effort": effort}, "tools": [], "tool_choice": "none", "service_tier": "default",
            "store": False, "stream": True}


def _active_account(store: auth.Store) -> tuple[str, dict]:
    # Use the same signed-in Freehand installation, not a shell/environment key or a task's files.
    if auth.auth_base() != _ISSUER:
        raise _NativeProblem("auth", "Native text-only dispatch requires the first-party ChatGPT login")
    try:
        st = store.path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or stat.S_IMODE(st.st_mode) & 0o077 or not 0 < st.st_size <= MAX_FRAME):
            raise ValueError("untrusted credential record")
        account = store.active()
        if not isinstance(account, dict) or account.get("issuer") != _ISSUER or account.get("plan_usage") is not True:
            raise ValueError("subscription grant not observed")
        scopes = account.get("scopes")
        client_id = account.get("client_id")
        if (not isinstance(scopes, list) or auth.PLAN_SCOPE not in scopes or "resource.invoke" not in scopes
                or not isinstance(client_id, str) or len(client_id) > 512
                or not client_id or client_id == auth.DYNAMIC_CLIENT_ID
                or not isinstance(account.get("subject"), str) or not account["subject"]
                or not isinstance(account.get("refresh_token"), str) or not account["refresh_token"]
                or str(account.get("token_type", "Bearer")).lower() != "bearer"):
            raise ValueError("subscription credential metadata incomplete")
        return "siwc:" + hashlib.sha256(client_id.encode()).hexdigest(), account
    except (OSError, AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise _NativeProblem("auth", "Sign in with ChatGPT in Freehand and authorize this workspace's plan usage") from None


def _check_token(token, account, *, allow_expired=False):
    try:
        if not isinstance(token, str) or len(token) > 16384 or not _JWT.fullmatch(token):
            raise ValueError("not an OAuth bearer")
        claims = auth.jwt_claims(token)  # routing check; OpenAI validates the signature, not this inspection
        if (claims.get("iss") != _ISSUER or claims.get("aud") != _ORIGIN
                or claims.get("sub") != account["subject"] or claims.get("client_id") != account["client_id"]
                or auth.PLAN_SCOPE not in str(claims.get("scope", "")).split()
                or "resource.invoke" not in str(claims.get("scope", "")).split()
                or type(claims.get("exp")) is not int or not allow_expired and claims["exp"] <= time.time()
                or type(claims.get("nbf")) is not int or claims["nbf"] > time.time()):
            raise ValueError("not the verified subscription credential")
    except (AttributeError, KeyError, TypeError, ValueError, auth.AuthError):
        raise _NativeProblem("auth", "The saved credential is not authorized for this ChatGPT subscription route") from None


def native_account_ref() -> str | None:
    """Nonsecret local account/workspace binding for an operator-approved route; not a provider quota check."""
    try:
        binding, account = _active_account(auth.Store())
        _check_token(account.get("access_token"), account, allow_expired=True)
        return binding
    except _NativeProblem:
        return None


def _plan_token(account_ref, timeout):
    store = auth.Store()
    binding, account = _active_account(store)
    if binding != account_ref:
        raise _NativeProblem("auth", "The active ChatGPT workspace does not match this approved Native route")
    _check_token(account.get("access_token"), account, allow_expired=True)
    try:
        token = store.access_token(timeout=timeout)
    except (auth.AuthError, OSError, AttributeError, KeyError, TypeError, ValueError):
        raise _NativeProblem("auth", "Could not renew the approved ChatGPT login in Freehand") from None
    observed, current = _active_account(store)
    if observed != binding or current.get("access_token") != token:
        raise _NativeProblem("auth", "The active ChatGPT login changed during preflight; no request submitted")
    _check_token(token, current)
    return token


def _api_problem(status=None, code=None):
    if status == 429 or code in ("subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable",
                                 "insufficient_quota", "rate_limit_exceeded", "usage_limit_reached"):
        return _NativeProblem("quota", "The ChatGPT plan did not provide quota for this request; no retry or fallback")
    if status == 402 or code in ("billing_hard_limit_reached", "payment_required"):
        return _NativeProblem("budget", "The provider reported a billing restriction; no chargeable fallback")
    if status in (401, 403) or code in (
        "chatpass_v2_scope_not_authorized", "chatpass_v2_invalid_authorization_context",
        "subscription_sharing_user_not_eligible", "subscription_sharing_invalid_user",
    ):
        return _NativeProblem("auth", "OpenAI did not authorize this ChatGPT workspace for the request")
    if status in (400, 404, 422) or code in (
        "subscription_sharing_unsupported_capability", "subscription_sharing_route_not_supported", "model_not_found",
    ):
        return _NativeProblem("unsupported", "The ChatGPT route did not accept the selected model or controls")
    if status is not None and 300 <= status < 400:
        return _NativeProblem("unsupported", "The first-party endpoint redirected; credentials were not forwarded")
    return _NativeProblem("runtime", "The ChatGPT request did not complete; no retry or fallback was attempted")


def _json_object(raw):
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (ValueError, RecursionError):
        pass
    raise _NativeProblem("protocol", "OpenAI returned an unusable response envelope")


@contextlib.contextmanager
def _https(token, method, path, timeout, payload=None):
    assert (method, path) in {("GET", "/v1/models"), ("POST", "/v1/responses")}
    # Direct TLS to a constant host, no automatic redirects, proxy env, SDK retry, or user config merge.
    conn = http.client.HTTPSConnection("api.openai.com", timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}", "User-Agent": auth.USER_AGENT,
                   "Accept": "text/event-stream" if payload is not None else "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=json.dumps(payload).encode() if payload is not None else None, headers=headers)
        with conn.getresponse() as response:
            if response.status != 200:
                # A redirect stays on this connection; the application never loads the Location.
                err = response.read(16384)
                raise _api_problem(response.status, auth.error_code(err.decode(errors="replace")))
            yield response
    finally:
        conn.close()


def _model_available(token, model, timeout):
    with _https(token, "GET", "/v1/models", timeout) as response:
        payload = response.read(MAX_FRAME + 1)
    if len(payload) > MAX_FRAME:
        raise _NativeProblem("protocol", "The ChatGPT plan model catalog exceeded the safe size")
    models = _json_object(payload).get("models")  # the ChatGPT catalog, not the API-key 'data' response
    if not isinstance(models, list):
        raise _NativeProblem("auth", "OpenAI did not return an eligible ChatGPT plan model catalog")
    if not any(isinstance(m, dict) and m.get("slug") == model and m.get("visibility") == "list" for m in models):
        raise _NativeProblem("unsupported", "The requested model is not listed for this ChatGPT workspace")


def _bounded_lines(response):
    total = 0
    while line := response.readline(MAX_FRAME + 1):
        total += len(line)
        if len(line) > MAX_FRAME or total > MAX_OUTPUT:
            raise _NativeProblem("protocol", "The ChatGPT response exceeded the safe size")
        yield line


def _model_matches(model, reported):
    # The requested documented alias can be reported as its dated snapshot, never a different family.
    return isinstance(reported, str) and (
        reported == model or reported.startswith(model) and _SNAPSHOT.fullmatch(reported[len(model):]) is not None
    )


def _guard_response(response, model, effort):
    if not isinstance(response, dict):
        raise _NativeProblem("protocol", "OpenAI did not return a readable response status")
    observed_model = response.get("model")
    if observed_model is not None and not _model_matches(model, observed_model):
        raise _NativeProblem("unsupported", "OpenAI reported a model different from the approved Native route")
    tier = response.get("service_tier")
    if tier not in (None, "default"):
        raise _NativeProblem("budget", "OpenAI reported a non-standard or unknown service tier")
    reasoning = response.get("reasoning")
    observed_effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    if observed_effort is not None and effort != observed_effort:
        raise _NativeProblem("unsupported", "OpenAI reported an effort different from the requested level")
    if response.get("tools") not in (None, []) or response.get("tool_choice") not in (None, "none", "auto"):
        raise _NativeProblem("permission", "OpenAI reported tools in a text-only request")
    return observed_model, observed_effort, False if tier == "default" else None


def _text_part(part):
    if (not isinstance(part, dict) or part.get("type") != "output_text" or part.get("annotations") not in (None, [])
            or not isinstance(part.get("text"), str)):
        raise _NativeProblem("permission", "The provider returned a refusal, tool annotation or non-text content")
    return part["text"]


def _text_item(item):
    if isinstance(item, dict) and item.get("type") == "reasoning":
        return ""
    if (not isinstance(item, dict) or item.get("type") != "message" or item.get("role") != "assistant"
            or not isinstance(item.get("content"), list)):
        raise _NativeProblem("permission", "The provider returned an unexpected tool or non-text output item")
    return "".join(map(_text_part, item["content"]))


def _text_usage(value):
    if not isinstance(value, dict):
        return {}
    observed = {k: value[k] for k in ("input_tokens", "output_tokens", "total_tokens")
                if type(value.get(k)) is int and value[k] >= 0}
    for group, name, target in (
        ("input_tokens_details", "cached_tokens", "cache_read_tokens"),
        ("output_tokens_details", "reasoning_tokens", "thinking_tokens"),
    ):
        detail = value.get(group)
        if isinstance(detail, dict) and type(detail.get(name)) is int and detail[name] >= 0:
            observed[target] = detail[name]
    return observed


def _response_stream(response, model, effort):
    done = {}
    for event_type, value in providers.iter_sse(_bounded_lines(response)):
        if value == "[DONE]":
            break
        frame = _json_object(value)
        kind = frame.get("type")
        if not isinstance(kind, str) or event_type not in (None, kind):
            raise _NativeProblem("protocol", "OpenAI returned mismatched stream event types")
        if kind in ("error", "response.failed"):
            detail = frame.get("response", {}) if kind == "response.failed" else frame
            error = (detail.get("error") or detail) if isinstance(detail, dict) else {}
            raise _api_problem(code=error.get("code") if isinstance(error, dict) else None)
        if kind == "response.incomplete":
            raise _NativeProblem("protocol", "OpenAI ended the request with an incomplete response")
        if kind in ("response.created", "response.in_progress", "response.completed"):
            data = frame.get("response")
            current_model, current_effort, effective_fast = _guard_response(data, model, effort)
            if kind != "response.completed":
                continue
            if data.get("status") != "completed" or not current_model or data.get("error"):
                raise _NativeProblem("protocol", "OpenAI did not confirm a complete response from the approved model")
            output = data.get("output", [])
            if not isinstance(output, list):
                raise _NativeProblem("protocol", "OpenAI returned an unreadable terminal output")
            # Validate both the item events and the final envelope before exposing any text.
            output_text = "".join(map(_text_item, output))
            streamed = "".join(done[index] for index in sorted(done))
            if output_text and streamed and output_text != streamed:
                raise _NativeProblem("protocol", "OpenAI returned inconsistent streamed and final text")
            text = output_text or streamed
            if not text.strip() or len(text.encode()) > _MAX_TEXT:
                raise _NativeProblem("protocol", "OpenAI did not return bounded nonempty final text")
            return {"kind": "completed", "text": text, "effective_model": current_model,
                    "effective_effort": current_effort, "effective_fast": effective_fast,
                    "usage": _text_usage(data.get("usage"))}
        if kind in ("response.output_item.added", "response.output_item.done"):
            text = _text_item(frame.get("item"))
            if kind.endswith(".done"):
                at = frame.get("output_index")
                if type(at) is not int or not 0 <= at < 128 or at in done:
                    raise _NativeProblem("protocol", "OpenAI returned invalid output item order")
                done[at] = text
        elif kind in ("response.content_part.added", "response.content_part.done"):
            _text_part(frame.get("part"))
        elif kind not in _SSE_TEXT:
            raise _NativeProblem("permission", "The provider streamed a refusal, tool event or unknown capability")
    raise _NativeProblem("protocol", "The ChatGPT stream ended without a completed response")


def _perform_text(prompt, model, effort, account_ref, timeout, on_start):
    body = _request_body(prompt, model, effort)
    token = _plan_token(account_ref, min(15, timeout))
    _model_available(token, model, min(15, timeout))
    on_start()
    with _https(token, "POST", "/v1/responses", timeout, body) as response:
        return _response_stream(response, model, effort)


class _NativeTextProtocol:
    def __init__(self, model, effort):
        self.requested_model, self.requested_effort = model, effort
        self.effective_model, self.effective_effort, self.terminal = None, None, None
        self.started = False

    def feed(self, raw):
        if self.terminal is not None:
            raise ValueError("data after Native terminal")
        tag = raw.get("kind")
        if tag == "started" and not self.started and set(raw) == {"kind"}:
            self.started = True
            return [{"kind": "started", "runtime": "native", "proposal_only": True,
                     "requested_model": self.requested_model, "requested_effort": self.requested_effort,
                     "requested_fast": False}]
        if tag in ("blocked", "failed") and isinstance(raw.get("reason"), str) and isinstance(raw.get("code"), str):
            self.terminal = _problem(raw["code"], raw["reason"])
            return []
        if tag != "completed" or not self.started or not _model_matches(self.requested_model, raw.get("effective_model")):
            raise ValueError("invalid Native text protocol")
        text = raw.get("text")
        self.effective_effort = raw.get("effective_effort")
        effective_fast = raw.get("effective_fast")
        if (not isinstance(text, str) or not text.strip() or self.effective_effort not in (None, self.requested_effort)
                or effective_fast is not None and effective_fast is not False):
            raise ValueError("invalid Native text result")
        settings = {"kind": "settings", "requested_model": self.requested_model,
                    "requested_effort": self.requested_effort, "requested_fast": False,
                    "effective_model": raw["effective_model"], "effective_effort": self.effective_effort,
                    "effective_fast": effective_fast, "effort_source": "provider_response" if self.effective_effort else None,
                    "fast_source": "provider_service_tier" if effective_fast is False else None}
        self.terminal = {**settings, "kind": "completed", "text": text, "proposal_only": True}
        usage = raw.get("usage")
        if not isinstance(usage, dict) or any(k not in {
            "input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "thinking_tokens",
        } or type(v) is not int or v < 0 for k, v in usage.items()):
            raise ValueError("unusable Native text usage")
        return [settings, *([{"kind": "usage", "raw": usage, "turn": 1, "scope": "invocation",
                             "cumulative": False}] if usage else [])]


def run_text_only(prompt: str, *, cwd: Path | str, model: str, effort: str | None = None,
                  account_verified: bool = False, overages_disabled: bool = False, account_ref: str | None = None,
                  cancel: Event | None = None, timeout: float = 120) -> Iterator[dict]:
    """Run the pinned subscription request in an empty, cancellable subprocess; never enter Freehand's tool loop."""
    if os.name != "posix":
        yield _problem("unsupported", "Native text-only dispatch requires macOS or POSIX")
        return
    if account_verified is not True or overages_disabled is not True:
        yield _problem("budget", "Verify this subscription workspace and disable extra credits before Native dispatch")
        return
    if not isinstance(account_ref, str) or not _BINDING.fullmatch(account_ref):
        yield _problem("auth", "Bind this Native route to the locally verified ChatGPT login before dispatch")
        return
    try:
        _request_body(prompt, model, effort)
        if (not Path(cwd).resolve(strict=True).is_dir() or type(timeout) not in (int, float)
                or not (0 < timeout <= 600 and math.isfinite(timeout))):
            raise _NativeProblem("input", "Invalid workspace or timeout")
    except _NativeProblem as exc:
        yield _problem(exc.code, str(exc))
        return
    except (OSError, TypeError, ValueError):
        yield _problem("input", "Invalid Native text request")
        return
    if cancel is not None and cancel.is_set():
        yield {"kind": "cancelled", "reason": "Stopped before launch"}
        return
    env = {key: os.environ[key] for key in ("HOME", "FREEHAND_HOME", "LANG", "LC_ALL", "LC_CTYPE") if key in os.environ}
    # -I ignores project PYTHONPATH and site customizations in user directories. The only extra import
    # path is this installation's resolved package directory (also works in an editable source checkout).
    bootstrap = "import sys; sys.path.insert(0, sys.argv.pop(1)); from freehand.hybrid.native import main; sys.exit(main())"
    args = [sys.executable, "-I", "-B", "-c", bootstrap, str(Path(__file__).resolve().parents[2]), "--text-only",
            _PLAN_ONLY, model, effort, account_ref, str(timeout)]
    with contextlib.ExitStack() as stack:
        try:
            scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="freehand-native-text-", dir="/tmp"))
            proc = subprocess.Popen(args, cwd=scratch, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True, bufsize=0)
        except OSError:
            yield _problem("launch", "The Native text-only worker could not start")
            return
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            stack.callback(pipe.close)
        stack.callback(_interrupt, proc)
        try:
            yield from _stream(proc, prompt.encode(), _NativeTextProtocol(model, effort), model, cancel,
                               time.monotonic() + timeout)
        except (OSError, ValueError):
            _interrupt(proc)
            yield _problem("protocol", "The Native text-only worker returned an unusable result")


def _text_main(args) -> int:
    if len(args) != 5 or args[0] != _PLAN_ONLY:
        return 2
    _, model, effort, account_ref, timeout = args

    def send(event):
        print(json.dumps(event, ensure_ascii=True), flush=True)

    try:
        deadline = float(timeout)
        if not _BINDING.fullmatch(account_ref) or not 0 < deadline <= 600:
            raise _NativeProblem("input", "Invalid Native text worker controls")
        prompt = sys.stdin.buffer.read(MAX_FRAME + 1)
        if len(prompt) > MAX_FRAME:
            raise _NativeProblem("input", "Input exceeded the Native text size limit")
        result = _perform_text(prompt.decode("utf-8"), model, effort, account_ref, deadline,
                               lambda: send({"kind": "started"}))
    except _NativeProblem as exc:
        send(_problem(exc.code, str(exc)))
        return 1
    except (OSError, RuntimeError, ValueError, http.client.HTTPException):
        send(_problem("network", "The first-party ChatGPT request failed; no retry or fallback"))
        return 1
    send(result)
    return 0


def main() -> int:
    if sys.argv[1:2] == ["--text-only"]:
        return _text_main(sys.argv[2:])
    # The text-only worker never imports or invokes these manual agent/tool entry points.
    from rich.console import Console

    from freehand import session, ui

    if len(sys.argv) != 4:
        return 2
    cwd = Path.cwd()
    model, effort, resume = sys.argv[1:]
    opts = {
        "provider": providers.RESPONSES,
        "api_base": providers.get(providers.RESPONSES).api_base,
        "auth": "chatgpt",
        "model": model,
        "service_tier": "default",
        "request_extra": {},
    }
    if effort:
        opts["reasoning_effort"] = effort
    config = session.new_config(cwd, interactive=False, overrides=opts)
    if effort and config["reasoning_effort"] != effort:
        return 2
    if session.credentials_problem(config):
        return 2
    text = sys.stdin.read().strip()
    if not text:
        return 2
    if resume:
        directory = session.sessions_dir() / resume
        if not directory.is_dir() or resume != directory.name:
            return 2
        saved = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        if saved.get("workdir") != str(cwd) or any(saved.get(k) != opts[k] for k in opts if k != "reasoning_effort"):
            return 2
    else:
        directory = session.create(cwd, interactive=False, overrides=opts, project=False)
        (directory / "task.md").write_text(text + "\n", encoding="utf-8")
    console = Console(stderr=True, highlight=False)
    code, _ = ui.run_headless(directory, console=console, json_out=sys.stdout,
                              message=text if resume else None, overrides=opts if resume else None)
    return code


if __name__ == "__main__":
    sys.exit(main())
