"""Locally authorized routes for workers whose approved plan mode is text-only.

This module cannot widen a plan's effects. The caller validates the durable approved node and runs
the winning route through that runtime's restricted adapter, not its general-purpose tool loop.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace

from freehand.hybrid.policy import PolicyLedger, Route, RouteRequest, configured_options, configured_request

_TEXT_RUNTIMES = frozenset({"claude", "native"})
_LEGACY_MODEL = "claude-opus-5-5"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,179}\Z", re.ASCII)
_PIN_KEYS = frozenset({"runtime", "model", "effort", "task_class", "min_quality"})


def _identifier(value, name, *, blank=False):
    if blank and (value is None or value == ""):
        return None
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"Invalid text dispatch {name}.")
    return value


def _pin(name, *values):
    pinned = {_identifier(value, name, blank=True) for value in values} - {None}
    if len(pinned) > 1:
        raise ValueError(f"The operator and reviewed role {name} pins conflict.")
    return next(iter(pinned), None)


def _config_object(value, keys, name):
    if not isinstance(value, Mapping) or not set(value) <= keys:
        raise ValueError(f"Invalid trusted {name} configuration.")
    return value


def _min_quality(value):
    if type(value) is not int or value < 1:
        raise ValueError("Automatic text dispatch requires a positive local quality rating.")
    return value


def _model_text_verified(profile, model):
    variants = profile.get("model_profiles", {})
    model_profile = variants.get(model, {})
    models = profile.get("models", ())
    configured_default = profile.get("model") or (models[0] if len(models) == 1 else None)
    default = profile.get("verified_text_only") if model == configured_default else None
    return model_profile.get("verified_text_only", default) is True


def text_worker_routes(ledger: PolicyLedger, config: Mapping, *, role: Mapping | None = None
                       ) -> tuple[list[Route], RouteRequest]:
    """Load evidence for this reviewed text-only node; dispatch only after atomic PolicyLedger.reserve.

    `config` is read from trusted local configuration; `role` is loaded from the current verified
    plan scope. No fields are taken from model-generated nodes or from an incoming worker request.
    An absent `text_dispatch` section keeps prior Claude-only behavior; presence opts into verified
    text-only and task-class quality gates on every route. No probe, model call, or spend here.
    """
    if not isinstance(config, Mapping) or not isinstance(config.get("runtimes", {}), Mapping):
        raise ValueError("Invalid runtime configuration.")
    runtimes = config.get("runtimes", {})
    if role is not None and (not isinstance(role, Mapping) or role.get("archived")):
        raise ValueError("The reviewed role is unavailable.")
    local_role = role or {}
    role_runtime, role_model = local_role.get("preferred_runtime"), local_role.get("preferred_model")
    role_effort = local_role.get("preferred_effort")
    if "text_dispatch" not in config:
        runtime = _pin("runtime", "claude", role_runtime)
        claude = runtimes.get("claude")
        default = claude.get("model") if isinstance(claude, Mapping) else None
        model = _pin("model", role_model) or _identifier(default, "model", blank=True) or _LEGACY_MODEL
        effort = _pin("effort", role_effort)
        chosen = {"claude": claude}
        routes = configured_options(ledger, chosen)
        return routes, configured_request(
            routes, chosen, runtime=runtime, model=model, effort=effort, min_quality=0, fast=False,
        )

    section = _config_object(config["text_dispatch"], _PIN_KEYS | {"runtimes", "roles"}, "text_dispatch")
    allowed = section.get("runtimes", ["claude"])
    if (not isinstance(allowed, list) or not 1 <= len(allowed) <= len(_TEXT_RUNTIMES)
            or not all(isinstance(item, str) and item in _TEXT_RUNTIMES for item in allowed)
            or len(set(allowed)) != len(allowed)):
        raise ValueError("Only the restricted Claude and Native adapters are eligible for automatic text dispatch.")
    roles = section.get("roles", {})
    if not isinstance(roles, Mapping) or any(
        not isinstance(key, str) or not _ID.fullmatch(key)
        or not isinstance(value, Mapping) or not set(value) <= _PIN_KEYS
        for key, value in roles.items()
    ):
        raise ValueError("Invalid text dispatch role configuration.")
    role_id = _identifier(local_role.get("id"), "role ID", blank=True)
    local = roles.get(role_id, {})
    runtime = _pin("runtime", section.get("runtime"), local.get("runtime"), role_runtime)
    if runtime is not None and runtime not in allowed:
        raise ValueError("The pinned runtime is not enabled for automatic text dispatch.")
    model = _pin("model", section.get("model"), local.get("model"), role_model)
    effort = _pin("effort", section.get("effort"), local.get("effort"), role_effort)
    base_class = _identifier(section.get("task_class", "text"), "task class")
    task_class = _identifier(local.get("task_class", base_class), "task class")
    base_quality = _min_quality(section.get("min_quality", 1))
    quality = max(base_quality, _min_quality(local.get("min_quality", base_quality)))
    selected = {key: runtimes[key] for key in allowed if key in runtimes and (runtime is None or runtime == key)}
    candidates = configured_options(ledger, selected, task_class=task_class)
    # Restricted workers open a new invocation; a legacy context-affinity score cannot imply cache portability.
    routes = [replace(route, affinity=0) for route in candidates
              if _model_text_verified(selected[route.runtime], route.model)]
    return routes, configured_request(
        routes, selected, runtime=runtime, model=model, effort=effort, min_quality=quality, fast=False,
    )
