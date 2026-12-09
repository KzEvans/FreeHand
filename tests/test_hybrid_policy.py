"""Offline acceptance for quota-safe routing and the four separate accounting records."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from freehand.hybrid.policy import PolicyLedger, QuotaWindow, Route, RouteRequest, UsageSample


def route(**kw):
    d = dict(provider="google", runtime="agy", model="m", account="account-a", pool="shared",
             quality=3, tools=frozenset({"read", "write"}), efforts=frozenset({"high"}),
             windows=("period", "week"), verified=True, billing="subscription")
    return Route(**{**d, **kw})


def quotas(ledger, *, account="account-a", observed=10, amounts=(3, 6), valid_until=50, unit="requests"):
    for name, remaining, reset in zip(("period", "week"), amounts, (60, 100)):
        ledger.observe(QuotaWindow("google", account, "shared", name, unit, remaining, observed,
                                  valid_until, reset, "provider-test"))


def test_two_shared_windows_atomic_and_no_optimistic_reuse(tmp_path):
    path = tmp_path / "policy.db"
    with PolicyLedger(path) as a, PolicyLedger(path) as b:
        quotas(a, amounts=(1, 8))
        r = route()
        req = RouteRequest(min_quality=3, model="m", tools=frozenset({"write"}), effort="high")
        with ThreadPoolExecutor(max_workers=2) as pool:
            fs = [pool.submit(db.reserve, str(i), [r], req, now=20) for i, db in enumerate((a, b))]
            decisions = [f.result() for f in fs]
        assert sorted(d.status for d in decisions) == ["ready", "wait"]
        winner = str(next(i for i, d in enumerate(decisions) if d.status == "ready"))
        assert a.reserve(winner, [r], req, now=20).status == "wait"
        assert a.release(winner, consumed=True, now=21)
        assert b.choose([r], req, now=22).reset_at == 60
        quotas(b, observed=23, amounts=(1, 7))
        assert a.choose([r], req, now=24).status == "ready"
    with PolicyLedger(path) as after_restart:
        assert after_restart.reserve(winner, [route()], req, now=24).status == "wait"


def test_unknown_stale_expired_and_nonmatching_units_do_not_launch(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        req = RouteRequest()
        assert db.choose([route()], req, now=11).status == "wait"
        quotas(db, amounts=(None, 100))
        assert db.choose([route()], req, now=11).status == "wait"
        quotas(db, observed=12, amounts=(2, 100), valid_until=15)
        assert db.choose([route()], req, now=11).status == "wait"  # future observation
        assert db.choose([route()], req, now=15).status == "wait"
        quotas(db, observed=20, unit="pct")
        assert db.choose([route()], req, now=21).status == "wait"
        per_window = {(r.provider, r.account, r.pool, w): ("pct", .5) for r in [route()] for w in r.windows}
        assert db.choose([route()], replace(req, estimates=per_window), now=21).status == "ready"
        req = replace(req, estimated_units=None, unit="pct")
        assert db.choose([route()], req, now=21).status == "wait"
        # Missing the weekly observation never grants the daily budget by accident.
        missing = replace(route(), windows=("period", "missing"))
        assert db.choose([missing], replace(req, estimated_units=.2), now=22).status == "wait"


def test_reject_paid_unverified_and_locked_changes(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        quotas(db)
        req = RouteRequest(min_quality=3, model="m", runtime="agy", account="account-a", effort="high",
                           tools=frozenset({"write"}))
        base = route()
        for candidate in [replace(base, billing="api"), replace(base, billing="credits"),
                          replace(base, verified=False), replace(base, host="remote"),
                          replace(base, runtime="native"), replace(base, model="similar-model"),
                          replace(base, account="account-b"), replace(base, tools=frozenset({"read"})),
                          replace(base, efforts=frozenset({"max"})), replace(base, quality=2),
                          replace(base, windows=())]:
            assert db.choose([candidate], req, now=12).status == "wait"
        assert db.choose([base], replace(req, fast=True), now=12).status == "wait"
        assert db.choose([replace(base, fast_included=True)], replace(req, fast=True), now=12).status == "ready"
        assert db.choose([base], replace(req, context_tokens=1), now=12).status == "wait"
        assert db.choose([base], req, now=12).route == base
        quotas(db, observed=13, amounts=(0, 6))
        assert db.choose([base, replace(base, billing="credits")], req, now=14).status == "wait"


def test_shared_pool_across_model_names_separate_accounts_affinity(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        quotas(db, amounts=(2, 8))
        quotas(db, account="account-b", amounts=(2, 8))
        req = RouteRequest(min_quality=3, estimated_units=2)
        orig = route()
        same = replace(orig, model="other")
        affinity = replace(orig, account="account-b", affinity=1)
        assert db.choose([orig, affinity], req, now=11).route == affinity
        assert db.reserve("run", [orig], req, now=11).status == "ready"
        assert db.choose([same], req, now=12).status == "wait"
        assert db.choose([affinity], req, now=12).status == "ready"
        assert db.release("run", consumed=False, now=12)  # Never submitted.
        assert db.choose([same], req, now=12).status == "ready"


def test_provider_observation_wins_but_old_snapshots_do_not_erase_it(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        quotas(db)
        quotas(db, observed=15, amounts=(0, 0))
        quotas(db, observed=10, amounts=(20, 20))
        assert [w["remaining"] for w in db.windows()] == [0, 0]
        assert db.choose([route()], RouteRequest(), now=18).reset_at == 100


def agy(turn, counters, **kw):
    result = dict(attempt="r", scope="process-1", seq=turn, event_id=f"result-{turn}", counters=counters,
                  source="agy.result", starts_at_zero=True, provider="google", account="a", pool="p",
                  runtime="agy", model="m", project="project", activity="review", source_version="fixture-v1")
    return UsageSample(**{**result, **kw})


def test_agy_replay_cumulative_not_turn_sum_or_quota_debit(tmp_path):
    # Official headless fixture: second result is cumulative, and total excludes cache reads there.
    one = agy(1, {"input_tokens": 30384, "output_tokens": 4, "thinking_tokens": 0,
                  "cache_read_tokens": 0, "total_tokens": 30388})
    two = agy(2, {"input_tokens": 30662, "output_tokens": 8, "thinking_tokens": 0,
                  "cache_read_tokens": 30214, "total_tokens": 30670})
    with PolicyLedger(tmp_path / "d") as db:
        assert db.record_usage(one).increments["total_tokens"] == 30388
        assert db.record_usage(two).increments == {
            "input_tokens": 278, "output_tokens": 4, "thinking_tokens": 0,
            "cache_read_tokens": 30214, "total_tokens": 282,
        }
        assert db.record_usage(two).status == "duplicate"
        assert db.record_usage(replace(two, seq=3, event_id="step", source="agy.step")).status == "conflict"
        assert not db.amounts() and not db.windows()
        row, = db.totals(project="project")
        assert row["counters"]["total_tokens"] == 30670 and row["counters"]["cache_read_tokens"] == 30214
        assert row["samples"] == 2 and not row["partial"] and row["activity"] == "review"
        assert not db.totals(project="different")


def test_resumed_unknown_counter_does_not_bill_whole_history_and_retains_partial(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        s = agy(7, {"total_tokens": 22222}, starts_at_zero=False)
        assert db.record_usage(s).increments == {"total_tokens": None}
        assert db.record_usage(replace(s, seq=8, event_id="next", counters={"total_tokens": 22240})).increments == {
            "total_tokens": 18,
        }
        assert db.record_usage(replace(s, seq=5, event_id="late")).status == "stale"
        assert db.record_usage(replace(s, seq=9, event_id="reset", counters={"total_tokens": 1})).status == "conflict"
        assert db.record_usage(replace(s, seq=8, event_id="next", counters={"total_tokens": 2})).status == "conflict"
        row, = db.totals(attempt="r")
        assert row["counters"] == {"total_tokens": 18} and row["partial"]
        assert row["unknown"] == ["total_tokens"]


def test_delta_event_out_of_order_duplicate_missing_and_modes(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        d = agy(2, {"input_tokens": 100, "output_tokens": 0}, mode="delta", source="native.turn")
        assert db.record_usage(d).status == "recorded"
        earlier = replace(d, seq=1, event_id="earlier", counters={"input_tokens": 7, "cache_read_tokens": None})
        assert db.record_usage(earlier).status == "recorded"
        assert db.record_usage(earlier).status == "duplicate"
        assert db.record_usage(replace(d, seq=3, event_id="another", mode="cumulative")).status == "conflict"
        row, = db.totals()
        assert row["counters"] == {"input_tokens": 107, "output_tokens": 0}
        assert set(row["unknown"]) == {"cache_read_tokens", "output_tokens"} and row["partial"]


@pytest.mark.parametrize("bad", [-1, True, 0.7, "123"])
def test_invalid_usage_rejected(tmp_path, bad):
    with PolicyLedger(tmp_path / "d") as db, pytest.raises(ValueError):
        db.record_usage(agy(1, {"total_tokens": bad}))


def test_money_idempotent_separate_from_usage_quota_and_equivalents(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        args = dict(source="fixture", reference="meter-1", project="proj", attempt="a", amount="0.42",
                    currency="USD", kind="price_estimate")
        assert db.record_amount(**args)
        assert not db.record_amount(**dict(args, amount="0.420"))
        assert db.record_amount(**dict(args, kind="confirmed_charge", amount="0"))
        assert {r["kind"] for r in db.amounts(project="proj")} == {"confirmed_charge", "price_estimate"}
        assert db.totals() == [] and db.windows() == []
        with pytest.raises(ValueError):
            db.record_amount(**dict(args, amount="0.52"))


def test_adapter_result_provenance_and_provider_specific_cache_semantics(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        route_info = dict(attempt="fresh", project="p", provider="anthropic", runtime="claude", model="opus",
                          account="pro", pool="a", new_process=True, source_version="synthetic")
        raw = {"input_tokens": 4, "output_tokens": 1, "cache_read_input_tokens": 72,
               "cache_creation_input_tokens": 10, "total_cost_usd": 0.01}
        event = dict(kind="usage", raw=raw, scope="invocation", turn=1, cumulative=True, delta=raw)
        assert db.record_result(event=event, **route_info).status == "recorded"
        assert db.record_result(event=event, **route_info).status == "duplicate"
        row, = db.totals()
        assert row["counters"] == {"input_tokens": 4, "output_tokens": 1, "cache_read_tokens": 72,
                                   "cache_write_tokens": 10}
        assert row["source"] == "claude.result" and row["source_version"] == "synthetic"
        assert not db.amounts()
        native = dict(route_info, attempt="resume", runtime="native", new_process=False)
        n_event = dict(kind="usage", cumulative=True, usage={"model_calls": 9, "cached_tokens": 1, "input_tokens": 20})
        assert all(v is None for v in db.record_result(event=n_event, **native).increments.values())
        with pytest.raises(ValueError):
            db.record_result(event=dict(event, raw={"cached_tokens": 1, "cache_read_tokens": 2}), **route_info)
        with pytest.raises(ValueError):
            db.record_result(event=dict(event, kind="tool"), **route_info)


def test_estimate_is_not_quota_and_same_timestamp_conflict_fails_closed(tmp_path):
    with PolicyLedger(tmp_path / "d") as db:
        w = QuotaWindow("google", "account-a", "shared", "period", "requests", 1, 11, 30, 40, "estimate",
                        confidence="estimated", source_version="1")
        db.observe(w)
        r = route(windows=("period",))
        assert db.choose([r], RouteRequest(), now=12).status == "wait"
        assert db.windows()[0]["confidence"] == "estimated"
        db.observe(replace(w, observed_at=13, confidence="verified", source="authenticated-provider"))
        assert db.choose([r], RouteRequest(), now=14).status == "ready"
        assert db.choose([r], RouteRequest(provider="unrelated"), now=14).status == "wait"
        assert not db.observe(replace(w, observed_at=13, remaining=0))
        assert db.windows()[0]["remaining"] is None and db.windows()[0]["confidence"] == "unknown"
        assert db.choose([r], RouteRequest(), now=14).status == "wait"
        db.observe(replace(w, observed_at=15, confidence="manual", source="owner verified"))
        assert db.reserve("r", [r], RouteRequest(), now=16).status == "ready"
        assert db.reservations("r")[0]["state"] == "active"


def test_configured_auto_routing_honors_quality_and_per_model_estimate(tmp_path):
    from freehand.hybrid.policy import configured_options, configured_request

    obs = {"window": "week", "remaining": 4, "observed_at": 1, "valid_until": 40,
           "source": "published-fixture", "unit": "pct", "source_version": "1.0"}
    cfg = {
        "agy": {
            "verified_subscription": True, "verified_no_overage": True, "account": "a", "quota_pool": "q",
            "model": "strong", "models": ["strong", "peer", "unverified"], "quality": 4, "efforts": ["high"],
            "quality_by_task": {"code": 4}, "tools": ["code"], "windows": ["week"], "quota_unit": "pct",
            "estimated_units": 6, "observations": [obs], "model_profiles": {
                "peer": {"quality": 4, "quality_by_task": {"code": 4}, "efforts": ["high"], "tools": ["code"],
                         "estimates": {"week": {"unit": "pct", "amount": 2}}},
            },
        },
        "claude": {"verified_subscription": True, "verified_no_overage": False},
        "native": {
            "verified_subscription": True, "verified_no_overage": True, "account": "b", "quota_pool": "q",
            "models": ["low"], "quality": 1, "quality_by_task": {"code": 1}, "windows": ["week"],
            "quota_unit": "requests", "estimated_units": 1,
            "observations": [dict(obs, unit="requests", remaining=500)],
        },
    }
    with PolicyLedger(tmp_path / "d") as db:
        routes = configured_options(db, cfg, task_class="code")
        req = configured_request(routes, cfg, min_quality=4, effort="high", tools=["code"])
        assert db.reserve("attempt", routes, req, now=2).route.model == "peer"
        assert db.reservations("attempt")[0]["amount"] == 2
        assert db.choose(routes, replace(req, model="strong"), now=2).status == "wait"
        assert db.choose(routes, replace(req, model="unverified"), now=2).status == "wait"
        assert db.choose(routes, replace(req, runtime="claude"), now=2).status == "wait"
        assert db.choose(routes, replace(req, provider="openai"), now=2).status == "wait"
        assert "a" in {r["account"] for r in db.windows()}
        assert all(r["source_version"] == "1.0" and r["confidence"] == "manual" for r in db.windows())
        other = configured_options(db, cfg, task_class="new-unknown-task-class")
        assert db.choose(other, configured_request(other, cfg), now=2).status == "wait"


def test_configured_missing_unit_estimate_never_grants_unverified_spending(tmp_path):
    from freehand.hybrid.policy import configured_options, configured_request

    cfg = {"agy": {"verified_subscription": True, "verified_no_overage": True,
                   "account": "a", "quota_pool": "q", "models": ["m"], "quality": 3, "quota_unit": "pct",
                   "observations": [{"window": "default", "remaining": 0.88, "observed_at": 1, "valid_until": 5,
                                     "source": "fixture"}]}}
    with PolicyLedger(tmp_path / "d") as db:
        routes = configured_options(db, cfg)
        assert db.choose(routes, configured_request(routes, cfg), now=2).status == "wait"
