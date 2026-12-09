"""Local, subscription-only routing and accounting. Reading the ledger never contacts a provider.

A route is a verified capability, not an inferred entitlement based on its model name. Quota snapshots,
reservations, model counters and money are four different records; none converts into another.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path


@dataclass(frozen=True)
class Route:
    provider: str
    runtime: str
    model: str
    account: str                      # Opaque nonsecret reference, never a credential.
    pool: str
    quality: int = 0                   # Task-class specific, assigned by the caller from evidence.
    tools: frozenset[str] = frozenset()
    efforts: frozenset[str] = frozenset()
    windows: tuple[str, ...] = ("default",)
    verified: bool = False             # Effective auth, model and controls verified for this route.
    billing: str = "unknown"           # "subscription" means overages and API fallback are disabled.
    fast_included: bool = False
    context_tokens: int = 0            # Unknown capacity cannot satisfy a positive requirement.
    host: str = "local"
    affinity: int = 0                  # Prefers an existing applicable working context; never overrides quality.


@dataclass(frozen=True)
class RouteRequest:
    min_quality: int = 0
    tools: frozenset[str] = frozenset()
    model: str | None = None
    runtime: str | None = None
    account: str | None = None
    effort: str | None = None
    fast: bool = False
    context_tokens: int = 0
    host: str = "local"
    estimated_units: float | None = 1
    unit: str = "requests"
    # Optional per-provider/window estimates in native units. Never convert percentages between providers.
    estimates: Mapping[tuple[str, str, str, str], tuple[str, float]] = field(default_factory=dict)
    provider: str | None = None
    pool: str | None = None
    route_estimates: Mapping[tuple[str, ...], tuple[str, float]] = field(default_factory=dict)


@dataclass(frozen=True)
class QuotaWindow:
    provider: str
    account: str
    pool: str
    window: str
    unit: str
    remaining: float | None
    observed_at: float
    valid_until: float
    reset_at: float | None
    source: str
    confidence: str = "verified"
    source_version: str = ""


@dataclass(frozen=True)
class Decision:
    status: str                        # ready or wait
    route: Route | None
    reason: str
    reset_at: float | None = None


_METRICS = frozenset({
    "input_tokens", "output_tokens", "thinking_tokens", "total_tokens", "cache_read_tokens",
    "cache_write_tokens", "uncached_input_tokens", "model_calls", "tool_requests", "duration_ms",
    "repeated_read_tokens", "maintenance_tokens",
})


@dataclass(frozen=True)
class UsageSample:
    attempt: str
    scope: str                         # Unique process or provider-verified counter epoch, not a display name.
    event_id: str
    seq: int                           # Provider sequence or turn ordinal; stable across replay.
    counters: Mapping[str, int | None]
    source: str                        # One authoritative stream per scope, e.g. "agy.result".
    mode: str = "cumulative"           # cumulative or delta; a scope must not switch between the two.
    starts_at_zero: bool = False       # True only if a fresh process baseline is established.
    provider: str = ""
    runtime: str = ""
    model: str = ""
    account: str = ""
    pool: str = ""
    project: str = ""
    activity: str = "worker"           # Include bot, worker, retries, review and maintenance in the same report.
    observed_at: float | None = None
    source_version: str = ""


@dataclass(frozen=True)
class UsageResult:
    status: str                        # recorded, duplicate, stale, or conflict
    increments: dict[str, int | None]
    partial: bool


_SQL = """
CREATE TABLE IF NOT EXISTS hp_windows (
    provider TEXT, account TEXT, pool TEXT, window TEXT, unit TEXT NOT NULL, remaining REAL,
    observed REAL NOT NULL, expires REAL NOT NULL, resets REAL, source TEXT NOT NULL,
    PRIMARY KEY(provider,account,pool,window)
);
CREATE TABLE IF NOT EXISTS hp_window_provenance (
    provider TEXT, account TEXT, pool TEXT, window TEXT, confidence TEXT NOT NULL, version TEXT NOT NULL,
    PRIMARY KEY(provider,account,pool,window),
    FOREIGN KEY(provider,account,pool,window) REFERENCES hp_windows(provider,account,pool,window)
);
CREATE TABLE IF NOT EXISTS hp_runs (
    attempt TEXT PRIMARY KEY, route TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL, ended REAL
);
CREATE TABLE IF NOT EXISTS hp_holds (
    attempt TEXT, provider TEXT, account TEXT, pool TEXT, window TEXT, unit TEXT NOT NULL, amount REAL NOT NULL,
    PRIMARY KEY(attempt,provider,account,pool,window), FOREIGN KEY(attempt) REFERENCES hp_runs(attempt)
);
CREATE INDEX IF NOT EXISTS hp_pool ON hp_holds(provider,account,pool,window);
CREATE TABLE IF NOT EXISTS hp_usage (
    attempt TEXT, scope TEXT, seq INTEGER, event TEXT NOT NULL, source TEXT NOT NULL, mode TEXT NOT NULL,
    route TEXT NOT NULL, project TEXT NOT NULL, activity TEXT NOT NULL, raw TEXT NOT NULL, delta TEXT NOT NULL,
    partial INTEGER NOT NULL, observed REAL NOT NULL, version TEXT NOT NULL, origin INTEGER NOT NULL,
    PRIMARY KEY(attempt,scope,seq), UNIQUE(attempt,scope,event)
);
CREATE TABLE IF NOT EXISTS hp_money (
    source TEXT, ref TEXT, project TEXT NOT NULL, attempt TEXT NOT NULL, kind TEXT NOT NULL, amount TEXT NOT NULL,
    currency TEXT NOT NULL, observed REAL NOT NULL, PRIMARY KEY(source,ref,kind)
);
"""


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _ident(*values):
    if any(not isinstance(s, str) or not s.strip() or len(s) > 512 for s in values):
        raise ValueError("expected non-empty identifiers of at most 512 characters")


def _number(n, name):
    if isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) or n < 0:
        raise ValueError(f"{name} must be a finite non-negative number")


def _now(t):
    t = time.time() if t is None else t
    _number(t, "time")
    return t


def _route_dict(r):
    return {**asdict(r), "tools": sorted(r.tools), "efforts": sorted(r.efforts)}


def _request_key(req):
    d = asdict(req)
    d["tools"] = sorted(req.tools)
    for field_name in ("estimates", "route_estimates"):
        d[field_name] = sorted((list(k), list(v)) for k, v in getattr(req, field_name).items())
    return _json(d)


def _blocked(route, req):
    if route.verified is not True or route.billing != "subscription":
        return "unverified subscription-only billing"
    if (route.quality < req.min_quality or not set(req.tools) <= set(route.tools)
            or route.context_tokens < req.context_tokens or route.host != req.host):
        return "quality, tool, host or context requirement not met"
    if any(wanted is not None and wanted != actual for wanted, actual in (
        (req.model, route.model), (req.runtime, route.runtime), (req.account, route.account),
        (req.provider, route.provider), (req.pool, route.pool),
    )):
        return "locked route mismatch"
    if req.effort is not None and req.effort not in route.efforts:
        return "requested effort not verified"
    if req.fast and route.fast_included is not True:
        return "fast is paid, unsupported or unverified"
    if not route.windows or len(set(route.windows)) != len(route.windows):
        return "applicable quota windows unknown"
    return ""


_WINDOW = """SELECT w.*,p.confidence,p.version AS source_version FROM hp_windows w
             LEFT JOIN hp_window_provenance p USING(provider,account,pool,window)"""


class PolicyLedger:
    """SQLite-backed, deterministic policy state. Multiple instances may safely reserve the same pool."""

    def __init__(self, path: str | Path):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(_SQL)

    def close(self):
        with self._lock:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def _tx(self, write=True):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def observe(self, window: QuotaWindow) -> bool:
        """Store a first-hand snapshot in the provider's own units; ignore stale or conflicting replays."""
        w = window
        _ident(w.provider, w.account, w.pool, w.window, w.unit, w.source)
        for v in (w.observed_at, w.valid_until):
            _number(v, "observation time")
        if w.valid_until < w.observed_at:
            raise ValueError("valid_until precedes observed_at")
        if w.remaining is not None:
            _number(w.remaining, "remaining")
        if w.reset_at is not None:
            _number(w.reset_at, "reset time")
        if w.confidence not in {"verified", "manual", "estimated", "unknown"}:
            raise ValueError("unknown quota confidence")
        key = (w.provider, w.account, w.pool, w.window)
        with self._tx() as db:
            old = db.execute(_WINDOW + " WHERE w.provider=? AND w.account=? AND w.pool=? AND w.window=?",
                             key).fetchone()
            if old is not None and old["observed"] == w.observed_at:
                if old["remaining"] != w.remaining or old["unit"] != w.unit:
                    # Two incompatible readings with identical timestamps cannot safely grant new spending.
                    db.execute("UPDATE hp_windows SET remaining=NULL WHERE provider=? AND account=? AND pool=?"
                               " AND window=?", key)
                    db.execute("UPDATE hp_window_provenance SET confidence='unknown' WHERE provider=? AND account=?"
                               " AND pool=? AND window=?", key)
                return False
            cur = db.execute(
                """INSERT INTO hp_windows VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(provider,account,pool,window)
                   DO UPDATE SET unit=excluded.unit, remaining=excluded.remaining, observed=excluded.observed,
                   expires=excluded.expires, resets=excluded.resets, source=excluded.source
                   WHERE excluded.observed>hp_windows.observed""",
                (*key, w.unit, w.remaining, w.observed_at, w.valid_until, w.reset_at, w.source),
            )
            if cur.rowcount == 1:
                db.execute("INSERT OR REPLACE INTO hp_window_provenance VALUES (?,?,?,?,?,?)",
                           (*key, w.confidence, w.source_version))
                return True
            return False

    def windows(self) -> list[dict]:
        """Raw observed windows and provenance; no summing reset periods or arbitrarily normalizing units."""
        with self._tx(False) as db:
            rows = db.execute(_WINDOW + " ORDER BY w.provider,w.account,w.pool,w.window").fetchall()
        return [dict(row) for row in rows]

    def reservations(self, attempt: str) -> list[dict]:
        """The approved route's local estimates, separately from metered usage and actual charges."""
        with self._tx(False) as db:
            rows = db.execute("SELECT h.*,r.state,r.ended FROM hp_holds h JOIN hp_runs r USING(attempt)"
                              " WHERE h.attempt=? ORDER BY h.window", (attempt,)).fetchall()
        return [dict(row) for row in rows]

    def _select(self, db, routes, req, now):
        _number(req.min_quality, "minimum quality")
        _number(req.context_tokens, "requested context capacity")
        reasons, retry_times = [], []
        for r in sorted(routes, key=lambda v: (-v.affinity, -v.quality, v.provider, v.runtime, v.model, v.account)):
            _ident(r.provider, r.runtime, r.model, r.account, r.pool, r.host, *r.windows)
            label = f"{r.runtime}/{r.model}/{r.account}"
            blocked, holds, resets, unknown = _blocked(r, req), [], [], False
            if blocked:
                reasons.append(f"{label}: {blocked}")
                continue
            for window in r.windows:
                key = (r.provider, r.account, r.pool, window)
                w = db.execute(_WINDOW + " WHERE w.provider=? AND w.account=? AND w.pool=? AND w.window=?",
                               key).fetchone()
                rkey = (r.provider, r.runtime, r.model, r.account, r.pool, window)
                unit, amount = req.route_estimates.get(rkey, req.estimates.get(key, (req.unit, req.estimated_units)))
                if amount is not None:
                    _number(amount, "reservation estimate")
                if (not w or w["confidence"] not in {"verified", "manual"} or w["remaining"] is None
                        or not w["observed"] <= now < w["expires"]
                        or (w["resets"] is not None and w["resets"] <= now)):
                    reasons.append(f"{label}: {window} allowance unverified or stale")
                    unknown = True
                    continue
                if amount is None or amount <= 0 or unit != w["unit"]:
                    reasons.append(f"{label}: no positive {window} estimate in reported units")
                    unknown = True
                    continue
                pending = db.execute(
                    """SELECT h.unit,h.amount FROM hp_holds h JOIN hp_runs r USING(attempt)
                       WHERE provider=? AND account=? AND pool=? AND window=?
                       AND (state='active' OR (state='spent' AND ended>=?))""",
                    (*key, w["observed"]),
                ).fetchall()
                if any(hold["unit"] != unit for hold in pending):
                    reasons.append(f"{label}: pending reservation unit changed")
                    unknown = True
                    continue
                if amount > w["remaining"] - sum(h["amount"] for h in pending):
                    reasons.append(f"{label}: insufficient {window} allowance")
                    if w["resets"] is not None:
                        resets.append(w["resets"])
                    else:
                        unknown = True
                    continue
                holds.append((*key, unit, amount))
            if len(holds) == len(r.windows):
                return Decision("ready", r, "verified subscription route meets requirements"), holds
            if resets and not unknown:
                retry_times.append(max(resets))  # All windows of this candidate must recover.
        return Decision("wait", None, "; ".join(reasons) or "no eligible route",
                        min(retry_times) if retry_times else None), []

    def choose(self, routes: Sequence[Route], request: RouteRequest, *, now=None) -> Decision:
        """Preview only; call reserve before dispatching."""
        with self._tx(False) as db:
            return self._select(db, routes, request, _now(now))[0]

    def reserve(self, attempt_id: str, routes: Sequence[Route], request: RouteRequest, *, now=None) -> Decision:
        """Check and reserve all applicable windows atomically. A replay never authorizes a second dispatch."""
        _ident(attempt_id)
        now, req = _now(now), _request_key(request)
        with self._tx() as db:
            existing = db.execute("SELECT * FROM hp_runs WHERE attempt=?", (attempt_id,)).fetchone()
            if existing:
                reason = "attempt already reserved or settled" if existing["request"] == req else "attempt ID conflict"
                return Decision("wait", None, reason)
            d, holds = self._select(db, routes, request, now)
            if d.route:
                db.execute("INSERT INTO hp_runs VALUES (?,?,?,'active',NULL)",
                           (attempt_id, _json(_route_dict(d.route)), req))
                db.executemany("INSERT INTO hp_holds VALUES (?,?,?,?,?,?,?)",
                               [(attempt_id, *h) for h in holds])
            return d

    def release(self, attempt_id: str, *, consumed: bool = True, now=None) -> bool:
        """Free immediately only if no execution was submitted. Otherwise retain until a later provider snapshot."""
        _ident(attempt_id)
        if type(consumed) is not bool:
            raise ValueError("consumed must be explicit")
        with self._tx() as db:
            cur = db.execute("UPDATE hp_runs SET state=?,ended=? WHERE attempt=? AND state='active'",
                             ("spent" if consumed else "unused", _now(now), attempt_id))
            return cur.rowcount == 1

    def record_usage(self, sample: UsageSample) -> UsageResult:
        """Ingest one authoritative numeric event. Do not also pass step totals for an AGY result stream.

        Conflicting identity/mode/source/sequence is rejected without modifying the accepted ledger. A resumed
        cumulative scope with an unknown starting value is retained as partial, not charged as a fresh session.
        """
        s = sample
        _ident(s.attempt, s.scope, s.event_id, s.source, s.activity)
        if not isinstance(s.seq, int) or isinstance(s.seq, bool) or not 0 <= s.seq < 2 ** 63:
            raise ValueError("invalid sequence")
        if type(s.starts_at_zero) is not bool:
            raise ValueError("counter baseline must be explicit")
        if s.mode not in {"delta", "cumulative"}:
            raise ValueError("unrecognized counter mode")
        raw = dict(s.counters)
        if not raw.keys() <= _METRICS:
            raise ValueError("unrecognized usage counter")
        for value in raw.values():
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("usage counters must be non-negative integers or unknown")
        route = _json(dict(provider=s.provider, runtime=s.runtime, model=s.model, account=s.account, pool=s.pool))
        raw_text = _json(raw)
        signature = (s.source, s.mode, route, s.project, s.activity, s.source_version)
        with self._tx() as db:
            key = (s.attempt, s.scope)
            dup = db.execute("SELECT * FROM hp_usage WHERE attempt=? AND scope=? AND (event=? OR seq=?)",
                             (*key, s.event_id, s.seq)).fetchone()
            fields = ("source", "mode", "route", "project", "activity", "version")
            if dup:
                same = (tuple(dup[f] for f in fields) == signature and dup["seq"] == s.seq
                        and dup["raw"] == raw_text and bool(dup["origin"]) == s.starts_at_zero)
                return UsageResult("duplicate" if same else "conflict", {}, not same or bool(dup["partial"]))
            prev = db.execute("SELECT * FROM hp_usage WHERE attempt=? AND scope=? ORDER BY seq DESC LIMIT 1",
                              key).fetchone()
            if prev and tuple(prev[f] for f in fields) != signature:
                return UsageResult("conflict", {}, True)
            if prev and s.seq < prev["seq"]:
                # A later cumulative snapshot already accounts for the earlier total. For independently additive
                # delta events, order does not matter: a late, previously unseen event must still be booked.
                if s.mode == "cumulative":
                    return UsageResult("stale", {}, bool(prev["partial"]))
            increments = raw.copy()
            if s.mode == "cumulative":
                before = json.loads(prev["raw"]) if prev else {}
                for k, value in raw.items():
                    if value is None:
                        continue
                    old = before.get(k)
                    if prev and old is not None and value < old:
                        # A provider counter reset is a new epoch, not a negative debit. Require an explicit scope.
                        return UsageResult("conflict", {}, True)
                    if prev and old is not None:
                        increments[k] = value - old
                    elif not prev and s.starts_at_zero:
                        increments[k] = value
                    else:
                        increments[k] = None
            partial = not raw or any(v is None for v in increments.values())
            db.execute("INSERT INTO hp_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (*key, s.seq, s.event_id, s.source, s.mode, route, s.project, s.activity, raw_text,
                        _json(increments), int(partial), _now(s.observed_at), s.source_version, int(s.starts_at_zero)))
            return UsageResult("recorded", increments, partial)

    def record_result(self, *, attempt: str, event: Mapping, provider: str, runtime: str, model: str,
                      account: str, pool: str, project: str, source_version: str = "",
                      new_process: bool = False, activity: str = "worker") -> UsageResult:
        """Ingest an adapter's result-only usage event. A new OS process resuming old counters is NOT zero-based.

        For native Freehand, meta.cached_tokens is already included in input_tokens. Some providers use
        different semantics; retain the provider and source, and never fabricate a universal total.
        """
        if event.get("kind") != "usage":
            raise ValueError("only canonical usage events are accepted")
        if type(event.get("cumulative")) is not bool:
            raise ValueError("counter mode was not provided")
        raw = event.get("raw", event.get("usage"))
        if not isinstance(raw, Mapping):
            raise ValueError("missing provider usage object")
        aliases = {"cached_tokens": "cache_read_tokens", "cache_read_input_tokens": "cache_read_tokens",
                   "cache_creation_input_tokens": "cache_write_tokens", "reasoning_tokens": "thinking_tokens",
                   "tool_calls": "tool_requests"}
        counters = {}
        for key, value in raw.items():
            key = aliases.get(key, key)
            if key not in _METRICS:
                continue  # In particular, never treat a reported cost in USD as a confirmed charge.
            if key in counters and counters[key] != value:
                raise ValueError("conflicting provider counter aliases")
            counters[key] = value
        turn = event.get("turn", 1 if runtime == "native" else None)
        if turn is None:
            raise ValueError("result has no stable turn ordinal")
        scope = str(event.get("scope", "invocation"))
        return self.record_usage(UsageSample(
            attempt=attempt, scope=scope, event_id=f"result:{turn}", seq=turn, counters=counters,
            source=f"{runtime}.result", mode="cumulative" if event.get("cumulative") is True else "delta",
            starts_at_zero=new_process, provider=provider, runtime=runtime, model=model, account=account,
            pool=pool, project=project, activity=activity, source_version=source_version,
        ))

    def totals(self, *, project: str | None = None, attempt: str | None = None) -> list[dict]:
        """Separate rows by account, model, project, activity and source. Absence is unknown, never zero.

        'counters' are sums of the *observed increments* only. 'unknown' names counters with incomplete coverage;
        e.g. an output-only event in a sequence with input stats means the input total is partial, not a zero input.
        """
        query = "SELECT * FROM hp_usage"
        args, conditions = [], []
        for col, val in (("project", project), ("attempt", attempt)):
            if val is not None:
                conditions.append(col + "=?")
                args.append(val)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY project,route,activity,source,version,observed,seq"
        groups = {}
        with self._tx(False) as db:
            for row in db.execute(query, args):
                key = tuple(row[k] for k in ("project", "route", "activity", "source", "version"))
                if key not in groups:
                    groups[key] = {**json.loads(row["route"]), "project": row["project"], "activity": row["activity"],
                                   "source": row["source"], "source_version": row["version"], "counters": {},
                                   "unknown": set(), "samples": 0, "partial": False}
                out = groups[key]
                delta = json.loads(row["delta"])
                if out["samples"]:
                    out["unknown"].update(out["counters"].keys() - delta.keys())
                    out["unknown"].update(delta.keys() - (out["counters"].keys() | out["unknown"]))
                out["samples"] += 1
                out["partial"] |= bool(row["partial"])
                for name, amount in delta.items():
                    if amount is None:
                        out["unknown"].add(name)
                    else:
                        out["counters"][name] = out["counters"].get(name, 0) + amount
        for out in groups.values():
            out["unknown"] = sorted(out["unknown"])
            out["partial"] |= bool(out["unknown"])
        return list(groups.values())

    def record_amount(self, *, source: str, reference: str, project: str, attempt: str, kind: str,
                      amount: str, currency: str, observed_at=None) -> bool:
        """Keep an API-equivalent estimate distinct from a provider-confirmed charge; never infer a charge."""
        _ident(source, reference, attempt, currency)
        if kind not in {"price_estimate", "confirmed_charge"}:
            raise ValueError("invalid amount kind")
        if len(currency) != 3 or not currency.isascii() or not currency.isalpha() or currency != currency.upper():
            raise ValueError("expected a three-letter uppercase currency code")
        try:
            value = Decimal(amount)
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("invalid monetary amount") from None
        if not value.is_finite() or value < 0:
            raise ValueError("invalid non-negative amount")
        with self._tx() as db:
            old = db.execute("SELECT * FROM hp_money WHERE source=? AND ref=? AND kind=?",
                             (source, reference, kind)).fetchone()
            if old:
                if (old["project"], old["attempt"], old["currency"], Decimal(old["amount"])) != (
                    project, attempt, currency, value
                ):
                    raise ValueError("amount observation identity conflict")
                return False
            db.execute("INSERT INTO hp_money VALUES (?,?,?,?,?,?,?,?)",
                       (source, reference, project, attempt, kind, str(value), currency, _now(observed_at)))
            return True

    def amounts(self, *, project: str | None = None) -> list[dict]:
        """Raw monetary observations; do not add estimates and charges or mix currencies."""
        with self._tx(False) as db:
            rows = db.execute("SELECT * FROM hp_money WHERE (? IS NULL OR project=?) ORDER BY observed,ref",
                              (project, project)).fetchall()
        return [dict(r) for r in rows]


_PROVIDERS = {"native": "openai", "claude": "anthropic", "agy": "google"}
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,179}", re.ASCII)


def _strings(value, name):
    if not isinstance(value, (list, tuple)) or any(not isinstance(x, str) for x in value):
        raise ValueError(f"{name} must be a list of identifiers")
    _ident(*value)
    if len(set(value)) != len(value):
        raise ValueError(f"duplicate {name}")
    return tuple(value)


def _profile(config, model):
    profiles = config.get("model_profiles", {})
    if not isinstance(profiles, Mapping) or not isinstance(profiles.get(model, {}), Mapping):
        raise ValueError("model_profiles must map model IDs to capability objects")
    models = _strings(config.get("models", ()), "models")
    default = config.get("model") or (models[0] if len(models) == 1 else None)
    # A runtime can advertise several model variants with different efforts and entitlements. Never copy one
    # model's quality/effort/price eligibility to another just because they are served by the same CLI.
    shared = {k: config[k] for k in ("host", "quota_pool", "windows", "quota_unit", "estimated_units",
                                      "estimates", "affinity") if k in config}
    return {**shared, **(config if model == default else {}), **profiles.get(model, {})}


def configured_options(ledger: PolicyLedger, runtimes: Mapping, *, task_class: str | None = None) -> list[Route]:
    """Load locally verified capabilities and quota observations; make no process, network or model calls.

    Unverified routes are not eligible. Model-specific 'quality' is a local evidence rating (0 = unassessed),
    not a vendor benchmark. When a task class is requested, only that class's explicit quality evidence is used.
    An alternate account or CLI subscription must not be inferred from a matching model name.
    """
    if not isinstance(runtimes, Mapping):
        raise ValueError("runtimes must be a configuration object")
    options = []
    for runtime, config in runtimes.items():
        if runtime not in _PROVIDERS or not isinstance(config, Mapping):
            continue
        if config.get("verified_subscription") is not True or config.get("verified_no_overage") is not True:
            continue
        provider = _PROVIDERS[runtime]
        account, default_pool = config.get("account"), config.get("quota_pool")
        _ident(account, default_pool)
        for obs in config.get("observations", []):
            if not isinstance(obs, Mapping):
                raise ValueError("invalid observation")
            pool = obs.get("quota_pool", default_pool)
            confidence = obs.get("confidence", "manual")
            try:
                w = QuotaWindow(provider, account, pool, obs["window"], obs.get("unit", config.get("quota_unit")),
                                obs["remaining"], obs["observed_at"], obs["valid_until"], obs.get("reset_at"),
                                obs["source"], confidence, obs.get("source_version", ""))
            except KeyError as exc:
                raise ValueError(f"missing quota field: {exc.args[0]}") from None
            ledger.observe(w)
        for model in _strings(config.get("models", ()), "models"):
            if not _MODEL.fullmatch(model):
                raise ValueError("invalid local capability model ID")
            profile = _profile(config, model)
            # Verification applies to configured account, not arbitrary overrides in a profile.
            if any(profile.get(flag, True) is not True for flag in ("verified_subscription", "verified_no_overage")):
                continue
            if profile.get("billing", "subscription") != "subscription":
                continue
            pool = profile.get("quota_pool", default_pool)
            tags = profile.get("quality_by_task", {})
            if not isinstance(tags, Mapping):
                raise ValueError("quality_by_task must map task classes to ratings")
            quality = tags.get(task_class, 0) if task_class is not None else profile.get("quality", 0)
            affinity = profile.get("affinity", 0)
            context = profile.get("context_tokens", 0)
            if not all(type(num) is int and num >= 0 for num in (quality, affinity, context)):
                raise ValueError("quality, affinity and context capacity must be non-negative integers")
            windows = _strings(profile.get("windows", ["default"]), "quota windows")
            tools = frozenset(_strings(profile.get("tools", []), "tools"))
            efforts = frozenset(_strings(profile.get("efforts", []), "efforts"))
            host = profile.get("host", "local")
            _ident(pool, host)
            options.append(Route(provider, runtime, model, account, pool, quality, tools, efforts, windows,
                                 True, "subscription", profile.get("fast_included") is True and runtime != "claude",
                                 context, host, affinity))
    return options


def configured_request(routes: Sequence[Route], runtimes: Mapping, **locked_requirements) -> RouteRequest:
    """Use route-specific estimates in provider units without averaging costs or adding quota percentages."""
    estimates = {}
    for r in routes:
        config = runtimes.get(r.runtime)
        if not isinstance(config, Mapping):
            raise ValueError("missing runtime budget configuration")
        p = _profile(config, r.model)
        per_window = p.get("estimates", {})
        if not isinstance(per_window, Mapping):
            raise ValueError("estimates must be a per-window mapping")
        for window in r.windows:
            local = per_window.get(window, {})
            if not isinstance(local, Mapping):
                raise ValueError("invalid per-window estimate")
            unit = local.get("unit", p.get("quota_unit"))
            _ident(unit)
            amount = local.get("amount", p.get("estimated_units", 1 if unit == "requests" else None))
            if amount is None:
                continue
            _number(amount, "estimated native units")
            estimates[(r.provider, r.runtime, r.model, r.account, r.pool, window)] = (unit, amount)
    # No implicitly usable budget or quality for automation; explicit manual selection can request min_quality=0.
    options = {"min_quality": 1, "estimated_units": None, **locked_requirements, "route_estimates": estimates}
    if "tools" in options:
        if isinstance(options["tools"], (bytes, str)):
            raise ValueError("required tools must be a collection")
        options["tools"] = frozenset(options["tools"])
    return RouteRequest(**options)
