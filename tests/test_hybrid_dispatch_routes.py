"""Route text-only workers under reviewed scope without driver, account or model calls."""
from __future__ import annotations

from copy import deepcopy

import pytest

from freehand.hybrid.dispatch_routes import text_worker_routes
from freehand.hybrid.policy import PolicyLedger


def profile(model, *, remaining=2, amount=1, quality=4, text=True, expiry=100, efforts=("high",)):
    return {
        "verified_subscription": True, "verified_no_overage": True, "account": "fixture",
        "quota_unit": "requests", "quota_pool": "shared", "model": model, "models": [model],
        "verified_text_only": text, "quality_by_task": {"text": quality}, "efforts": list(efforts),
        "estimated_units": amount,
        "observations": [{"window": "default", "remaining": remaining, "observed_at": 2,
                          "valid_until": expiry, "reset_at": 110, "source": "offline synthetic window"}],
    }


def dispatch(*, text_dispatch=None, claude=None, native=None):
    config = {"runtimes": {
        "claude": profile("claude-stub", **(claude or {})),
        "native": profile("gpt-stub", **(native or {})),
        "agy": profile("gemini-stub", quality=100),
    }}
    if text_dispatch is not None:
        config["text_dispatch"] = text_dispatch
    return config


def test_absent_feature_preserves_legacy_claude_only_hard_pin(tmp_path):
    config = dispatch(claude={"text": False, "quality": 0})
    with PolicyLedger(tmp_path / "d") as ledger:
        routes, req = text_worker_routes(ledger, config)
        assert req.runtime == "claude" and req.model == "claude-stub" and req.min_quality == 0
        d = ledger.reserve("legacy", routes, req, now=3)
        assert d.route.runtime == "claude"
        assert {r.runtime for r in routes} == {"claude"}
        assert {w["provider"] for w in ledger.windows()} == {"anthropic"}
        with pytest.raises(ValueError, match="pins conflict"):
            text_worker_routes(ledger, config, role={"id": "review", "preferred_runtime": "native"})


def test_opted_in_fresh_quality_checked_route_and_model_provider_fallback(tmp_path):
    cfg = dispatch(text_dispatch={"runtimes": ["claude", "native"], "min_quality": 4},
                   claude={"remaining": 1, "quality": 5}, native={"remaining": 2, "quality": 4})
    snapshot = deepcopy(cfg)
    with PolicyLedger(tmp_path / "d") as ledger:
        routes, req = text_worker_routes(ledger, cfg)
        assert cfg == snapshot
        assert req.fast is False and req.tools == frozenset()
        assert {r.runtime for r in routes} == {"claude", "native"}
        assert ledger.reserve("first", routes, req, now=3).route.runtime == "claude"
        assert ledger.reserve("second", routes, req, now=3).route.runtime == "native"
        assert {r["provider"] for r in ledger.reservations("second")} == {"openai"}
        assert ledger.reserve("first", routes, req, now=3).status == "wait"


@pytest.mark.parametrize("mode", ["stale", "missing", "unverified", "overage", "no-text", "no-quality", "below-floor"])
def test_opt_in_cannot_auto_route_without_each_requirement(tmp_path, mode):
    cfg = dispatch(text_dispatch={"runtimes": ["claude", "native"], "min_quality": 4},
                   claude={"remaining": 0})
    p = cfg["runtimes"]["native"]
    if mode == "stale":
        p["observations"][0]["valid_until"] = 3
    if mode == "missing":
        p["observations"] = []
    if mode == "unverified":
        p["verified_subscription"] = False
    if mode == "overage":
        p["verified_no_overage"] = False
    if mode == "no-text":
        p["verified_text_only"] = False
    if mode == "no-quality":
        p["quality"] = 100
        p["quality_by_task"] = {}
    if mode == "below-floor":
        p["quality_by_task"]["text"] = 3
    with PolicyLedger(tmp_path / "d") as ledger:
        routes, req = text_worker_routes(ledger, cfg)
        d = ledger.reserve("a", routes, req, now=3)
        assert d.status == "wait" and d.route is None and not ledger.reservations("a")


def test_role_class_quality_effort_and_model_pins(tmp_path):
    cfg = dispatch(text_dispatch={
        "runtimes": ["claude", "native"], "min_quality": 3,
        "roles": {"review": {"task_class": "evidence-review", "min_quality": 5, "effort": "max"}},
    })
    cfg["runtimes"]["native"]["quality_by_task"]["evidence-review"] = 5
    cfg["runtimes"]["native"]["efforts"].append("max")
    role = {"id": "review", "preferred_model": "gpt-stub", "preferred_runtime": "native",
            "quality": "unstructured prose cannot be a route rating"}
    with PolicyLedger(tmp_path / "d") as ledger:
        options, req = text_worker_routes(ledger, cfg, role=role)
        assert req.min_quality == 5 and req.effort == "max" and req.model == "gpt-stub"
        assert req.runtime == "native"
        assert ledger.reserve("approved", options, req, now=3).route.model == "gpt-stub"
        cfg["runtimes"]["native"]["efforts"] = ["high"]
        options, req = text_worker_routes(ledger, cfg, role=role)
        assert ledger.reserve("not-eligible", options, req, now=3).status == "wait"
        cfg["text_dispatch"]["model"] = "claude-stub"
        with pytest.raises(ValueError, match="pins conflict"):
            text_worker_routes(ledger, cfg, role=role)


def test_strict_role_floor_cannot_lower_global_floor_or_inherit_variant_attestation(tmp_path):
    cfg = dispatch(text_dispatch={
        "runtimes": ["native"], "min_quality": 4,
        "roles": {"review": {"min_quality": 2, "model": "gpt-variant"}},
    })
    p = cfg["runtimes"]["native"]
    p["models"].append("gpt-variant")
    p["model_profiles"] = {"gpt-variant": {"quality_by_task": {"text": 3}}}
    with PolicyLedger(tmp_path / "d") as ledger:
        options, req = text_worker_routes(ledger, cfg, role={"id": "review"})
        assert req.min_quality == 4
        assert [r.model for r in options] == ["gpt-stub"]
        assert ledger.reserve("uncertified", options, req, now=3).status == "wait"
        p["model_profiles"]["gpt-variant"]["verified_text_only"] = True
        options, req = text_worker_routes(ledger, cfg, role={"id": "review"})
        assert ledger.reserve("below", options, req, now=3).status == "wait"
        p["model_profiles"]["gpt-variant"]["quality_by_task"]["text"] = 4
        options, req = text_worker_routes(ledger, cfg, role={"id": "review"})
        assert ledger.reserve("ready", options, req, now=3).route.model == "gpt-variant"


@pytest.mark.parametrize("bad", [
    {"runtimes": ["claude", "agy"]}, {"runtimes": ["native", "native"]}, {"runtimes": "native"},
    {"runtimes": ["native"], "runtime": "claude"}, {"fast": True}, {"min_quality": False}, {"min_quality": 0},
    {"roles": {"review": {"billing": "credits"}}}, {"roles": {" ": {}}}, {"effort": "--fast"},
    {"task_class": " "}, {"roles": []},
])
def test_unsafe_worker_config_never_advertises_a_route(tmp_path, bad):
    with PolicyLedger(tmp_path / "d") as ledger, pytest.raises(ValueError):
        text_worker_routes(ledger, dispatch(text_dispatch=bad), role={"id": "review"})


def test_does_not_look_up_gemini_or_invoke_any_provider(tmp_path):
    cfg = dispatch(text_dispatch={"runtimes": ["native"], "model": "gpt-stub"})
    # A vendor line is not trusted by its presence, and unsupported providers are not consulted.
    cfg["runtimes"]["agy"]["observations"] = [{"invalid observation": True}]
    with PolicyLedger(tmp_path / "d") as ledger:
        options, req = text_worker_routes(ledger, cfg)
        assert ledger.choose(options, req, now=3).route.runtime == "native"
        assert all(w["provider"] == "openai" for w in ledger.windows())
