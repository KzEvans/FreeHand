"""Preflight reconciles local defaults without using live provider credentials."""
import json
import os

import pytest

from freehand.hybrid import runtime as rt


@pytest.fixture
def policy(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX Claude policy checks")
    home = tmp_path / "home"
    claude = home / ".claude"
    claude.mkdir(parents=True)
    cached = claude / "remote-settings.json"
    managed = tmp_path / "managed-settings.json"
    monkeypatch.setattr(rt, "_local_policy_paths", lambda _: [cached, managed])
    return cached, managed, {"HOME": str(home)}


@pytest.mark.parametrize("data", [b"{}", b"   { }\n"])
def test_empty_regular_remote_policy_cache_does_not_trigger_managed_block(policy, data):
    cache, managed, env = policy
    cache.write_bytes(data)
    rt._check_local_text_policy(env)
    assert cache.read_bytes() == data
    managed.write_bytes(b"{}")
    with pytest.raises(ValueError, match="managed settings"):
        rt._check_local_text_policy(env)


@pytest.mark.parametrize("data", [b"", b"null", b"[]", b"{broken", b'{"hooks":{}}', b"{} " * 2048])
def test_real_invalid_or_oversized_remote_policy_cache_remains_blocked(policy, data):
    cache, _, env = policy
    cache.write_bytes(data)
    with pytest.raises(ValueError, match="managed settings"):
        rt._check_local_text_policy(env)
    assert cache.read_bytes() == data


@pytest.mark.parametrize("kind", ["symlink", "parent_symlink", "directory", "fifo", "hardlink"])
def test_never_exempt_nonregular_or_redirected_remote_policy_cache(policy, kind):
    cache, _, env = policy
    other = cache.parent.parent / "other"
    if kind == "directory":
        cache.mkdir()
    elif kind == "fifo":
        os.mkfifo(cache)
    elif kind == "parent_symlink":
        cache.parent.rename(other)
        (other / cache.name).write_bytes(b"{}")
        cache.parent.symlink_to(other, target_is_directory=True)
    else:
        other.write_bytes(b"{}")
        if kind == "symlink":
            cache.symlink_to(other)
        else:
            os.link(other, cache)
    with pytest.raises(ValueError, match="managed settings"):
        rt._check_local_text_policy(env)


@pytest.fixture
def google_probe(tmp_path, monkeypatch):
    settings = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)

    def probe(raw_settings, version="1.5.22"):
        if raw_settings is not None:
            settings.write_bytes(raw_settings)
        calls = []

        def fake_query(argv, cwd, env, *, timeout=5):
            calls.append((argv[1:], timeout))
            if argv[1:] == ["--version"]:
                return f"agy version {version}"
            assert argv[1:] == ["usage", "--json"]
            return json.dumps({"auth_token": "private", "groups": [
                {"name": "Gemini", "remaining": 80, "external_id": "private"}]})

        monkeypatch.setattr(rt, "_query", fake_query)
        result = rt._probe("agy", tmp_path, {"HOME": str(tmp_path)}, "/fake/agy")
        if raw_settings is not None:
            assert settings.read_bytes() == raw_settings
        return result, calls

    return probe


@pytest.mark.parametrize("raw,overages,detail", [
    (b"{}", "local_default_off", "documented CLI default"),
    (b'{"notifications":true}', "local_default_off", "documented CLI default"),
    (b'{"useG1Credits":false}', "local_off", "explicitly off"),
])
def test_google_distinguishes_explicit_off_from_documented_default(google_probe, raw, overages, detail):
    result, calls = google_probe(raw)
    assert result["ready"] and result["auth"] == "subscription" and result["overages"] == overages
    assert detail in result["reason"] and "AI Credit Overages = Never" in result["reason"]
    assert result["quota"] == {"groups": [{"name": "Gemini", "remaining": 80}]}
    assert "private" not in json.dumps(result)
    assert calls == [(["--version"], 5), (["usage", "--json"], 25)]


@pytest.mark.parametrize("raw", [
    None, b"{bad", b"[]", b'{"notifications":NaN}', b'{"useG1Credits":true}', b'{"useG1Credits":null}', b'{"useG1Credits":0}',
    b'{"useG1Credits":"false"}', b'{"useG1Credits":true,"useG1Credits":false}',
    b'{"modelProvider":"gemini"}', b'{"gcp":{"project":"external"}}',
])
def test_google_does_not_use_default_on_missing_invalid_or_untrusted_settings(google_probe, raw):
    result, calls = google_probe(raw)
    assert result["ready"] is False and result["auth"] == "unknown"
    assert calls == [(["--version"], 5)]


def test_google_omission_not_accepted_on_old_cli(google_probe):
    result, calls = google_probe(b"{}", version="1.5.21")
    assert not result["ready"] and calls == [(["--version"], 5)]


def test_agy_read_only_usage_wrapper_preserves_nested_windows_without_account_fields():
    from freehand.hybrid.runtime import _agy_quota

    response = {
        "status": "SUCCESS", "num_turns": 0, "conversation_id": "unrelated", "usage": {"input_tokens": 0},
        "command": {"name": "usage", "data": {"description": "private detail", "groups": [
            {"name": "Test window", "private_identity": "ignore", "buckets": [
                {"window": "weekly", "remaining_fraction": .5, "reset_time": "2026-12-10T00:00:00Z"}
            ]}
        ]}},
    }
    quota = _agy_quota(response)
    assert quota["groups"][0]["buckets"][0]["remaining_fraction"] == .5
    assert "private" not in str(quota) and "conversation_id" not in str(quota)
    assert _agy_quota({**response, "num_turns": 1}) is None
    assert _agy_quota({**response, "usage": {"input_tokens": 99}}) is None
    assert _agy_quota({**response, "command": {"name": "run"}}) is None
