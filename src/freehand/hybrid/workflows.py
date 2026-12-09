"""Operator-defined bounded recipes. Model proposals can name one, never supply tools or arguments."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path

from freehand.hybrid.owned_outputs import output_name
from freehand.hybrid.tools_bridge import Scope, ToolBlocked, ToolBridge

_KEY = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_ARTIFACT = re.compile(r"[a-f0-9]{64}")
_BRIDGE = frozenset(("cua.status", "cua.permissions", "cua.windows", "ego.snapshot", "ego.screenshot", "ego.local_button"))


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _label(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid workflow description or scope.")
    return value


def workflows(config, project, *, resolve_worktree=None):
    """Validate only this project's trusted local recipes. Discovery never launches a driver."""
    raw = config.get("workflows", {})
    if not isinstance(raw, dict) or len(raw) > 40:
        raise ValueError("workflows must map up to 40 names to trusted local recipes.")
    result = {}
    for key, recipe in raw.items():
        if not isinstance(recipe, dict):
            raise ValueError("Invalid workflow recipe.")
        if recipe.get("project_id") != project:
            continue
        if not _KEY.fullmatch(key) or set(recipe) != {"project_id", "title", "steps"}:
            raise ValueError("Invalid workflow recipe fields.")
        title = _label(recipe["title"], 120)
        steps = recipe["steps"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= 8:
            raise ValueError("A workflow has 1–8 ordered steps.")
        normalized, display = [], []
        for step in steps:
            checked, label = _step(step, config, resolve_worktree)
            normalized.append(checked)
            display.append(label)
        fingerprint = _digest([project, key, title, normalized])
        binding = {"id": key, "title": title, "digest": fingerprint, "steps": display}
        if any(step["tool"] in {"output.write_text", "ego.local_button"} for step in normalized):
            binding["mutating"] = True
        result[key] = {
            "binding": binding,
            "steps": normalized,
        }
    return result


def _step(step, config, resolve_worktree=None):
    if not isinstance(step, dict):
        raise ValueError("Invalid workflow step.")
    tool = step.get("tool")
    if tool == "artifact.recheck":
        ref = step.get("artifact_id")
        if set(step) != {"tool", "artifact_id"} or not isinstance(ref, str) or not _ARTIFACT.fullmatch(ref):
            raise ValueError("Provide one registered artifact ID.")
        return dict(step), f"{tool} · {ref}"
    if tool == "output.write_text":
        if set(step) != {"tool", "worktree_task_id", "name", "text"}:
            raise ValueError("The exact destination and content must be in local configuration.")
        name = output_name(step["name"])
        task = step["worktree_task_id"]
        text = step["text"]
        if not isinstance(task, str) or not re.fullmatch(r"[a-f0-9]{32}", task):
            raise ValueError("Pin an explicit task worktree.")
        if (not isinstance(text, str) or not text.strip() or "\x00" in text
                or len(text.encode("utf-8")) > 65536):
            raise ValueError("Expected nonempty configured UTF-8 output up to 64 KiB.")
        version = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if resolve_worktree is None:
            raise ValueError("Bind the isolated worktree before reviewing this write recipe.")
        binding = resolve_worktree(task)
        label = f"{tool} · {binding['branch']}/hybrid-output/{name} · SHA-256 {version}"
        return dict(step, worktree=binding), label
    if not isinstance(tool, str) or tool not in _BRIDGE:
        raise ValueError("Only read-only or explicitly scoped local workflow tools are on the allowlist.")
    if set(step) - {"tool", "scope", "params"} or not isinstance(step.get("scope"), dict):
        raise ValueError("Invalid driver scope.")
    params, scope = step.get("params", {}), step["scope"]
    if not isinstance(params, dict):
        raise ValueError("Invalid tool parameters.")
    system = tool.split(".")[0]
    if system == "cua":
        if set(scope) != {"display"} or set(params) != ({"app"} if tool == "cua.windows" else set()):
            raise ValueError("Cua workflow steps require a named display and, for windows, one named app.")
        if params:
            _label(params["app"], 120)
    else:
        if set(scope) != {"profile", "space", "page"}:
            raise ValueError("Ego workflow steps require a named Profile, agent Space and Page.")
        if tool == "ego.local_button":
            from freehand.hybrid.tools_bridge import LoopbackButtonAction

            if set(params) != {"origin", "button_name", "before_status", "after_status"}:
                raise ValueError("Specify the exact local button and both expected statuses.")
            LoopbackButtonAction(**params)
        elif params:
            raise ValueError("Observation does not accept arbitrary parameters.")
    normalized = asdict(Scope(host="local", **scope))
    drivers = config.get("workflow_drivers", {})
    binary = drivers.get(system) if isinstance(drivers, dict) else None
    if not isinstance(binary, str) or not Path(binary).is_absolute():
        raise ValueError(f"Set an absolute path for the trusted {system} driver.")
    # Keep launch target changes, even replacing a binary at the same path, outside an existing approval.
    try:
        path = Path(binary).resolve(strict=True)
        st = path.stat()
    except OSError:
        raise ValueError(f"The trusted {system} driver is unavailable.") from None
    if not path.is_file() or not st.st_mode & 0o111:
        raise ValueError(f"The trusted {system} driver is not executable.")
    driver = [str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
    details = ", ".join(f"{k}={v}" for k, v in sorted({**scope, **params}.items()))
    label = f"{tool} · {details}"
    _label(label, 600)
    return {"tool": tool, "scope": normalized, "params": params, "driver": driver}, label


def bind_nodes(nodes, recipes, *, revision=False):
    """Replace untrusted recipe IDs with a server-owned display seal."""
    if not isinstance(nodes, list):
        raise ValueError("Invalid plan nodes.")
    result = []
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("Invalid plan node.")
        row = dict(node)
        if row.get("mode") == "workflow":
            selected = row.get("workflow")
            if revision and isinstance(selected, dict):
                selected = selected.get("id")
            if not isinstance(selected, str) or selected not in recipes:
                raise ValueError("The proposed recipe is not enabled in this project.")
            row["workflow"] = recipes[selected]["binding"]
        elif "workflow" in row:
            raise ValueError("A recipe belongs only on a workflow node.")
        result.append(row)
    return result


def perform_bridge(database: Path, attempt, index, step):
    driver, tool = step["driver"], step["tool"]
    path = Path(driver[0])
    try:
        st = path.stat()
    except OSError:
        raise ToolBlocked("Driver changed after approval.") from None
    if driver[1:] != [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]:
        raise ToolBlocked("Driver changed after approval.")
    artifacts = database.parent / "tool-artifacts"
    artifacts.mkdir(mode=0o700, exist_ok=True)
    if artifacts.is_symlink():
        raise ToolBlocked("The private tool artifact directory cannot be a link.")
    bridge = ToolBridge(database.with_name("tools.sqlite3"), binaries={tool.split(".")[0]: driver[0]},
                        artifacts_root=artifacts)
    lease = None
    try:
        lease = bridge.acquire(attempt, Scope(**step["scope"]))
        action = f"workflow-{attempt}-{index}"
        if tool == "ego.local_button":
            from freehand.hybrid.tools_bridge import LoopbackButtonAction

            result = bridge.run_loopback_button(lease, action, LoopbackButtonAction(**step["params"]))
            expected = "applied"
        else:
            result = bridge.dispatch(lease, action, tool, step["params"])
            expected = "observed"
        if not result.get("ok") or result["state"] != expected or result.get("replay"):
            raise ToolBlocked(f"{tool} could not obtain fresh evidence; check the target.")
        return {"tool": tool, "observation": action, **{k: result[k] for k in ("artifact", "image") if k in result}}
    finally:
        if lease:
            bridge.release(lease)
        bridge.close()
