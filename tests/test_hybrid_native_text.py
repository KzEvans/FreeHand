"""Native text jobs use fake OAuth records and a fake first-party transport, never provider credentials."""
import io
import json
import os
import subprocess
import time
from pathlib import Path
from threading import Event

import pytest

from freehand.hybrid import native

MODEL = "gpt-6.2-astra"
REF = "siwc:" + "f" * 64
TEXT = "Plain text; not a command: !tool"


def _token(**changes):
    claims = {
        "sub": "test-subject", "aud": "https://api.openai.com/v1", "client_id": "oaiapp_test-fixture",
        "iss": "https://auth.openai.com", "scope": "resource.invoke chatgpt.tokens.use.direct",
        "exp": int(time.time() + 3600), "nbf": int(time.time() - 60),
    }
    claims.update(changes)
    return "fake." + native.auth.b64url(json.dumps(claims).encode()) + ".not-a-live-signature"


@pytest.fixture
def account(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("Native worker requires POSIX")
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))
    monkeypatch.delenv("FREEHAND_AUTH_BASE", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "not-forwarded-demo-secret")
    record = {
        "subject": "test-subject", "client_id": "oaiapp_test-fixture", "issuer": "https://auth.openai.com",
        "plan_usage": True, "scopes": ["resource.invoke", "chatgpt.tokens.use.direct"],
        "token_type": "Bearer", "access_token": _token(), "refresh_token": "fake-refresh",
        "expires_at": time.time() + 3600,
    }

    def save(**changes):
        native.auth.Store(tmp_path).save({"active": "test-subject", "accounts": {"test-subject": record | changes}})

    save()
    return save


def _event(kind, **data):
    return {"type": kind, **data}


def _sse(frames):
    return b"".join(b"event: " + frame["type"].encode() + b"\ndata: " + json.dumps(frame).encode() + b"\n\n"
                    for frame in frames)


def _message(text="one answer"):
    return {"type": "message", "role": "assistant", "content": [
        {"type": "output_text", "text": text, "annotations": []}]}


def _completed(**changes):
    value = {"status": "completed", "model": MODEL, "service_tier": "default",
             "reasoning": {"effort": "high"}, "output": [_message()], "tools": [], "tool_choice": "none",
             "usage": {"input_tokens": 8, "output_tokens": 3, "total_tokens": 11,
                       "input_tokens_details": {"cached_tokens": 2}, "output_tokens_details": {"reasoning_tokens": 1},
                       "credential": "not-visible", "cost_usd": 4.99}}
    return _event("response.completed", response=value | changes)


@pytest.fixture
def fake_network(monkeypatch):
    log = []
    answers = []

    class Response(io.BytesIO):
        def __init__(self, status, content):
            super().__init__(content)
            self.status = status

    class Connection:
        def __init__(self, host, *, timeout):
            assert host == "api.openai.com" and 0 < timeout <= 120

        def request(self, method, path, *, body, headers):
            log.append((method, path, body, headers))

        def getresponse(self):
            assert answers, "unexpected network request/retry"
            return Response(*answers.pop(0))

        def close(self):
            pass

    monkeypatch.setattr(native.http.client, "HTTPSConnection", Connection)

    def seed(frames=None, *, get=None, post=None):
        answers.extend([get or (200, json.dumps({"models": [
            {"slug": MODEL, "visibility": "list"}, {"slug": "non-public-fixture", "visibility": "hidden"}],
            "private": "not-returned"}).encode())])
        if frames is not None:
            answers.append((200, _sse(frames)))
        if post is not None:
            answers.append(post)
        return log

    return seed


def test_one_subscription_request_bounded_text_and_no_tools(account, fake_network):
    log = fake_network([
        _event("response.created", response={"model": MODEL, "service_tier": "default", "tools": []}),
        _event("response.output_item.added", item={"type": "reasoning", "summary": []}, output_index=0),
        _event("response.reasoning_summary_text.delta", delta="not exposed"),
        _event("response.output_item.done", item={"type": "reasoning", "summary": []}, output_index=0),
        _event("response.output_text.delta", delta="one answer"),
        _event("response.output_item.done", item=_message(), output_index=1),
        _completed(model=MODEL + "-2026-12-08"),
    ])
    seen = []
    ref = native.native_account_ref()
    result = native._perform_text(TEXT, MODEL, "high", ref, 10, lambda: seen.append(len(log)))
    assert [(method, path) for method, path, _, _ in log] == [("GET", "/v1/models"), ("POST", "/v1/responses")]
    assert log[0][3]["Authorization"] == log[1][3]["Authorization"] and seen == [1]
    body = json.loads(log[1][2])
    assert body["model"] == MODEL and body["reasoning"] == {"effort": "high"}
    assert body["tools"] == [] and body["tool_choice"] == "none"
    assert body["stream"] is True and body["store"] is False and body["service_tier"] == "default"
    assert body["input"] == [{"role": "user", "content": TEXT}]
    assert not {"previous_response_id", "background", "api_key", "max_output_tokens"} & set(body)
    assert "not-forwarded" not in str(log[1][3])
    assert result == {"kind": "completed", "text": "one answer", "effective_model": MODEL + "-2026-12-08",
                      "effective_effort": "high", "effective_fast": False, "usage": {
                          "input_tokens": 8, "output_tokens": 3, "total_tokens": 11,
                          "cache_read_tokens": 2, "thinking_tokens": 1}}


@pytest.mark.parametrize("changes", [
    {"plan_usage": False}, {"scopes": ["profile"]}, {"issuer": "https://example.invalid"},
    {"access_token": "sk-api-key-not-allowed"}, {"access_token": _token(aud="https://example.invalid")},
    {"access_token": _token(scope="openid resource.invoke")}, {"access_token": _token(sub="different")},
    {"access_token": _token(client_id="different")}, {"access_token": _token(nbf=10**10)},
])
def test_unverified_and_api_key_records_never_reach_network(account, fake_network, changes):
    account(**changes)
    log = fake_network()
    assert native.native_account_ref() is None
    with pytest.raises(native._NativeProblem) as error:
        native._perform_text(TEXT, MODEL, "high", REF, 5, pytest.fail)
    assert error.value.code == "auth" and not log


def test_binding_mismatch_and_changed_login_block_before_network(account, fake_network, monkeypatch):
    log = fake_network()
    with pytest.raises(native._NativeProblem, match="does not match"):
        native._perform_text(TEXT, MODEL, "high", REF, 10, pytest.fail)
    ref = native.native_account_ref()

    def drift(*a, **kw):
        token = _token(client_id="oaiapp_changed-workspace")
        account(client_id="oaiapp_changed-workspace", access_token=token)
        return token

    monkeypatch.setattr(native.auth.Store, "access_token", drift)
    with pytest.raises(native._NativeProblem, match="changed during preflight"):
        native._perform_text(TEXT, MODEL, "high", ref, 10, pytest.fail)
    assert not log


@pytest.mark.parametrize("get,code", [
    ((200, b'{"data":[{"id":"gpt-6.2-astra"}]}'), "auth"),
    ((200, b'{"models":[{"slug":"gpt-6.2-astra","visibility":"hidden"}]}'), "unsupported"),
    ((200, b'{"models":[]}'), "unsupported"),
    ((303, b'{"location":"https://other.invalid"}'), "unsupported"),
    ((429, b'{"error":{"code":"subscription_sharing_usage_limit_exceeded","message":"not visible"}}'), "quota"),
])
def test_catalog_requires_current_visible_model_and_never_falls_back(account, fake_network, get, code):
    log = fake_network(get=get)
    with pytest.raises(native._NativeProblem) as error:
        native._perform_text(TEXT, MODEL, "high", native.native_account_ref(), 10, pytest.fail)
    assert error.value.code == code and "not visible" not in str(error.value)
    assert [row[0] for row in log] == ["GET"]


@pytest.mark.parametrize("frame,code", [
    (_event("response.output_item.added", item={"type": "function_call", "name": "write_fixture"}, output_index=0),
     "permission"),
    (_event("response.web_search_call.completed"), "permission"),
    (_event("response.refusal.delta", delta="not leaked"), "permission"),
    (_completed(output=[{"type": "computer_call"}]), "permission"),
    (_completed(output=[_message(" ")]), "protocol"),
    (_completed(model="gpt-6.2-sol"), "unsupported"),
    (_completed(reasoning={"effort": "low"}), "unsupported"),
    (_completed(service_tier="priority"), "budget"),
    (_completed(tools=[{"type": "web_search"}]), "permission"),
    (_event("response.incomplete"), "protocol"),
    (_event("response.failed", response={"error": {"code": "subscription_sharing_usage_unavailable"}}), "quota"),
])
def test_refusal_tool_model_drift_budget_and_quota_streams_never_complete(account, fake_network, frame, code):
    log = fake_network([_event("response.output_text.delta", delta="withheld"), frame])
    with pytest.raises(native._NativeProblem) as error:
        native._perform_text(TEXT, MODEL, "high", native.native_account_ref(), 15, lambda: None)
    assert error.value.code == code and len(log) == 2
    assert not any(text in str(error.value) for text in ("withheld", "not leaked", "write_fixture"))


def test_final_result_without_effort_or_speed_does_not_invent_evidence(account, fake_network):
    fake_network([_event("response.output_item.done", item=_message(), output_index=0),
                  _completed(output=[], service_tier=None, reasoning=None)])
    result = native._perform_text(TEXT, MODEL, "high", native.native_account_ref(), 10, lambda: None)
    assert result["text"] == "one answer"
    assert result["effective_effort"] is None and result["effective_fast"] is None


def test_real_child_no_login_never_enters_model_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "unregistered"))
    events = list(native.run_text_only(TEXT, cwd=tmp_path, model=MODEL, effort="high",
                                      account_verified=True, overages_disabled=True, account_ref=REF))
    assert len(events) == 1 and events[0]["kind"] == "blocked" and events[0]["code"] == "auth"


@pytest.mark.parametrize("controls", [
    {"account_verified": False}, {"overages_disabled": False}, {"account_ref": None},
    {"effort": None}, {"effort": "unsupported"}, {"model": "gpt-other"},
])
def test_parent_requires_trusted_flags_and_explicit_controls_before_process(tmp_path, monkeypatch, controls):
    monkeypatch.setattr(native.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected process"))
    kwargs = {"cwd": tmp_path, "model": MODEL, "effort": "high", "account_verified": True,
              "overages_disabled": True, "account_ref": REF}
    events = list(native.run_text_only(TEXT, **(kwargs | controls)))
    assert len(events) == 1 and events[0]["kind"] == "blocked"


@pytest.mark.parametrize("behaviour", ["success", "late-data", "cancel", "timeout"])
def test_parent_subprocess_protocol_empty_cwd_no_forwarded_secrets(tmp_path, monkeypatch, behaviour):
    if os.name != "posix":
        pytest.skip("Native worker requires POSIX")
    monkeypatch.setenv("OPENAI_API_KEY", "private")
    monkeypatch.setenv("FREEHAND_AUTH_BASE", "https://other.invalid")
    monkeypatch.setenv("PYTHONPATH", "/private-not-forwarded")
    monkeypatch.setenv("https_proxy", "https://proxy.invalid")
    genuine = subprocess.Popen

    def child(args, **kwargs):
        assert args[1:4] == ["-I", "-B", "-c"] and "--text-only" in args and TEXT not in args
        assert args[args.index("--text-only") + 1] == "--verified-subscription-no-credits"
        assert set(kwargs["env"]) <= {"HOME", "FREEHAND_HOME", "LANG", "LC_ALL", "LC_CTYPE"}
        assert Path(kwargs["cwd"]) != tmp_path and not any(Path(kwargs["cwd"]).iterdir())
        script = ("import sys,time,json; sys.stdin.read(); "
                  "print(json.dumps({'kind':'started'}),flush=True); ")
        if behaviour in ("cancel", "timeout"):
            script += "time.sleep(20)"
        else:
            fixture = {"kind": "completed", "text": "fixture", "effective_model": MODEL, "effective_effort": "high",
                       "effective_fast": False, "usage": {"input_tokens": 12}}
            script += "print(" + repr(json.dumps(fixture)) + ",flush=True)"
            if behaviour == "late-data":
                script += "; print(json.dumps({'kind':'tool'}),flush=True)"
        return genuine([args[0], "-I", "-c", script], **kwargs)

    monkeypatch.setattr(native.subprocess, "Popen", child)
    cancel = Event()
    events = native.run_text_only(TEXT, cwd=tmp_path, model=MODEL, effort="high", account_ref=REF,
                                  account_verified=True, overages_disabled=True, cancel=cancel,
                                  timeout=.35 if behaviour == "timeout" else 3)
    assert next(events)["kind"] == "started"
    if behaviour == "cancel":
        cancel.set()
    rest = list(events)
    kind = {"success": "completed", "late-data": "failed", "cancel": "cancelled", "timeout": "failed"}[behaviour]
    assert rest[-1]["kind"] == kind and not any("session_id" in event for event in rest)
    if behaviour == "success":
        assert rest[-1]["text"] == "fixture" and rest[1]["raw"] == {"input_tokens": 12}
    else:
        assert not any(event["kind"] == "completed" for event in rest)
