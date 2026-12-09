"""Settings adapters for official subscription CLIs; separate from API-key connections."""
from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from freehand.hybrid import runtime
from freehand.runtime import auth

_RUNTIMES = ("claude", "agy")


def _login(key):
    if key != "agy":
        raise ValueError("Sign in independently in official Claude Code. This app does not offer Claude.ai login.")
    if sys.platform != "darwin":
        raise ValueError("Open your terminal and use the displayed sign-in command.")
    env = runtime._child_env(key)
    exe = shutil.which(key, path=env["PATH"])
    if not exe:
        raise ValueError("Official CLI not installed or not found. Install it first, then check again.")
    # Terminal owns the interactive TTY. Never pass browser-supplied command text, a project directory or secrets.
    with tempfile.NamedTemporaryFile(mode="w", prefix="Freehand-sign-in-", suffix=".command",
                                     encoding="utf-8", delete=False) as script:
        path = Path(script.name)
        script.write('#!/bin/sh\n/bin/rm -f -- "$0"\ncd /tmp || exit 1\nexec ' +
                     shlex.join(["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()), exe, "acp", "--login"]) + "\n")
    try:
        path.chmod(0o700)
        subprocess.run(["/usr/bin/open", "-b", "com.apple.Terminal", str(path)], timeout=8,
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        path.unlink(missing_ok=True)
        raise ValueError("Terminal did not open. Use the displayed command in your own terminal.") from exc
    return {"launched": True}


def action(hub, data):
    if set(data) != {"runtime", "action"} or not isinstance(data["runtime"], str) or data["runtime"] not in _RUNTIMES:
        raise ValueError("Choose an official subscription CLI.")
    key = data["runtime"]
    if data["action"] == "login":
        return _login(key)
    if data["action"] != "check":
        raise ValueError("Unsupported subscription connection action.")
    with tempfile.TemporaryDirectory(prefix="freehand-subscription-check-") as cwd:
        observed = runtime.probe(key, cwd)
    service = hub.hybrid
    cfg = (service._config().get("runtimes") or {}).get(key, {}) if service else {}
    attested = cfg.get("verified_subscription") is True and cfg.get("verified_no_overage") is True
    path = (service.config_path if service else None) or auth.home() / "hybrid" / "settings.json"
    return {"runtime": key, "installed": observed["installed"], "version": observed.get("version"),
            "login_detected": observed.get("auth") == "subscription", "reason": observed["reason"],
            "individual": observed.get("individual_subscription") is True, "quota_reported": bool(observed.get("quota")),
            "overages": observed.get("overages", "unknown"), "policy_configured": attested,
            "configured_model": cfg.get("model") if attested else None, "settings_path": str(path),
            "scope": "bot_and_tasks" if key == "claude" else "supervised_tasks",
            "mac_login": key == "agy" and sys.platform == "darwin", "observed_at": observed.get("observed_at")}
