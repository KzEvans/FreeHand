"""Opt-in local project service outside the upstream execution loop."""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from freehand.hybrid.state import Store

RUNTIMES = {
    "claude": ("Claude Code · Claude Pro", "claude-opus-5-5"),
    "agy": ("Antigravity · Google AI Pro", ""),
    "native": ("Freehand Native · ChatGPT", ""),
}
IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,179}")
REQUEST_ID = re.compile(r"[0-9a-fA-F-]{16,64}")


def field(data, key, default=None, size=16000):
    raw = data.get(key)
    if raw is None or raw == "":
        if default is not None:
            return default
        raise ValueError(f"Missing {key}.")
    if not isinstance(raw, str) or not raw.strip() or len(raw) > size or "\0" in raw:
        raise ValueError(f"Invalid {key}.")
    return raw.strip()


def _request_id(data: dict) -> str:
    rid = field(data, "request_id", uuid.uuid4().hex, 64)
    if not REQUEST_ID.fullmatch(rid):
        raise ValueError("Invalid request ID.")
    return rid.lower()


def _native_stream(prompt, *, cwd, model, effort, cancel, resume_id=None):
    if resume_id and not IDENT.fullmatch(resume_id):
        raise ValueError("Invalid native session ID.")
    args = [sys.executable, "-m", "freehand.hybrid.native", model, effort, resume_id or ""]
    env = dict(os.environ)
    env.pop("OPENAI_API_KEY", None)
    with subprocess.Popen(args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, start_new_session=True, env=env) as process:
        ended = threading.Event()

        def stop():
            while not ended.wait(.1):
                if not cancel.is_set():
                    continue
                try:
                    os.killpg(process.pid, signal.SIGINT)
                    if not ended.wait(2):
                        os.killpg(process.pid, signal.SIGTERM)
                    if not ended.wait(2):
                        os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return

        threading.Thread(target=stop, daemon=True).start()
        terminal = None
        try:
            yield {"kind": "started"}
            with process.stdin:
                process.stdin.write(prompt)
            for line in process.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                match event.get("type"):
                    case "session":
                        yield {"kind": "session", "session_id": event.get("id")}
                    case "text":
                        yield {"kind": "output", "text": event.get("text", "")}
                    case "tool_start" | "tool_end":
                        yield {"kind": "tool", "state": event["type"]}
                    case "result":
                        if isinstance(event.get("usage"), dict):
                            yield {"kind": "usage", "usage": event["usage"], "cumulative": True}
                        terminal = {"kind": "completed", "text": str(event.get("summary") or "")[:16000]}
            process.wait()
        finally:
            ended.set()
        if cancel.is_set():
            yield {"kind": "cancelled", "reason": "Stopped; reconcile any external actions before retrying."}
        elif process.returncode or terminal is None:
            yield {"kind": "failed", "reason": "Native run did not complete."}
        else:
            yield terminal


class Service:
    def __init__(self, root: Path, database: Path, config_path: Path | None = None):
        self.root = root.resolve()
        self.database = database
        self.config_path = config_path
        self.lock = threading.RLock()
        self.active: dict[str, tuple[threading.Event, threading.Thread]] = {}
        self.database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in (database, database.with_name("policy.sqlite3")):
            fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        with Store(database):
            pass

    def busy(self) -> bool:
        with self.lock:
            return bool(self.active)

    def close(self) -> None:
        with self.lock:
            active = list(self.active.values())
            for stop, _ in active:
                stop.set()
        for _, thread in active:
            thread.join(timeout=2)

    def _config(self):
        if self.config_path is None:
            return {}
        with self.config_path.open(encoding="utf-8") as file:
            raw = file.read(128001)
        if len(raw) > 128000:
            raise ValueError("Hybrid local configuration is too large.")
        value = json.loads(raw)
        if not isinstance(value, dict) or not isinstance(value.get("runtimes", {}), dict):
            raise ValueError("Invalid Hybrid local configuration.")
        return value

    def _workdir(self, data: dict) -> Path:
        relative = Path(field(data, "workspace", ".", 1000))
        target = (self.root / relative).resolve()
        if relative.is_absolute() or not target.is_relative_to(self.root) or not target.is_dir():
            raise ValueError("Workspace must be an existing directory inside the server project.")
        return target

    def get(self, name: str, query: dict):
        if name == "capabilities":
            configured = self._config().get("runtimes", {})
            return {"runtimes": [
                {"id": runtime, "label": label, "default_model": model,
                 "status": "configured" if runtime in configured else "unverified",
                 "reason": "Launch checks subscription and fresh quota."
                 if runtime in configured else "Local subscription and runtime not verified."}
                for runtime, (label, model) in RUNTIMES.items()
            ] + [{"id": "auto", "label": "自动：仅符合质量门槛的订阅",
                  "status": "policy-gated", "reason": "No paid fallback; unassessed routes are ineligible."}]}
        if name == "tools":
            from freehand.hybrid.tools_bridge import tool_catalog, tool_help
            if query.get("name"):
                return {"tool": tool_help(field(query, "name", size=180))}
            return {"tools": tool_catalog(str(query.get("q", ""))[:200])}
        with Store(self.database) as store:
            if name == "projects":
                return {"projects": store.list_projects()}
            if name == "roles":
                return {"roles": store.list_roles(field(query, "project_id", size=180))}
            if name == "recovery":
                return store.recovery()
            if name == "timeline":
                project_id = field(query, "project_id", size=180)
                return {"timeline": store.timeline(project_id, after=int(query.get("after", 0)), limit=100)}
            if name == "usage":
                from freehand.hybrid.policy import PolicyLedger
                project_id = field(query, "project_id", size=180)
                store.get_project(project_id)
                with PolicyLedger(self.database.with_name("policy.sqlite3")) as ledger:
                    return {"usage": ledger.totals(project=project_id)}
            if name == "board":
                project_id = field(query, "project_id", size=180)
                board = store.board(project_id)
                cursor = store.timeline_tail(project_id, limit=100)
                board["timeline"] = cursor
                return board
            if name in {"memory", "memory-history"}:
                vault, project = self._vault_project(store, query)
                if name == "memory-history":
                    return {"versions": vault.history(project, field(query, "note_id", size=180))}
                if query.get("note_id"):
                    return {"note": vault.read(project, field(query, "note_id", size=180))}
                return {"notes": vault.list(project, query=str(query.get("q", ""))[:200])}
        raise KeyError("Unknown Hybrid view.")

    def _vault_project(self, store, data):
        from freehand.hybrid.memory import VaultMemory
        vault = self._config().get("obsidian_vault")
        if not isinstance(vault, str) or not Path(vault).is_absolute():
            raise ValueError("Set an explicit Obsidian vault in the trusted local configuration.")
        project = field(data, "project_id", size=180)
        store.get_project(project)
        return VaultMemory(Path(vault)), project

    def _memory_write(self, store, name, data):
        vault, project = self._vault_project(store, data)
        source = field(data, "source", size=800)
        if name == "memory-create":
            return {"note": vault.create(project, category=field(data, "category", size=50),
                                         body=field(data, "text"), source=source,
                                         status=field(data, "status", "proposed", 50))}
        note = field(data, "note_id", size=180)
        version = field(data, "expected_version", size=80)
        if name == "memory-update":
            return {"note": vault.update(project, note, expected_version=version, body=field(data, "text"),
                                         source=source, status=field(data, "status", "", 50) or None)}
        return {"note": vault.rollback(project, note, version=field(data, "version", size=80),
                                       expected_version=version, source=source)}

    def post(self, name: str, data: dict):
        with self.lock, Store(self.database) as store:
            if name in {"memory-create", "memory-update", "memory-rollback"}:
                return self._memory_write(store, name, data)
            if name == "projects":
                return {"project": store.create_project(field(data, "name", size=200))}
            if name == "roles":
                return {"role": store.create_role(
                    field(data, "project_id", size=180), field(data, "name", size=200),
                    kind=field(data, "kind", "fixed", 50), task_id=field(data, "task_id", "", 180) or None,
                    description=field(data, "description", "", 2000),
                    preferred_runtime=field(data, "runtime", "", 20) or None,
                    preferred_model=field(data, "model", "", 180) or None,
                )}
            if name == "bot":
                project = field(data, "project_id", size=180)
                message = field(data, "text")
                title = " ".join(message.split())[:180]
                request_id = _request_id(data)
                task = store.create_task(project, title, role="主 bot", task_id="bot-" + request_id)
                recorded = store.timeline(project, task_id=task["id"], limit=3, important_only=True)
                messages = [event["payload"].get("text") for event in recorded if event["kind"] == "user"]
                if not messages:
                    store.post_message(project, "user", message, task_id=task["id"])
                elif messages != [message]:
                    raise ValueError("Request ID already used with a different message.")
                opts = {key: data[key] for key in ("workspace", "runtime", "model", "effort") if key in data}
                opts["request_id"] = request_id
                opts["instruction"] = message
                opts["activity"] = "bot"
                return {"task": task, **self._launch(store, task["id"], opts)}
            if name == "tasks":
                return {"task": store.create_task(field(data, "project_id", size=180),
                                                  field(data, "title", size=200),
                                                  parent_id=field(data, "parent_id", "", 180) or None,
                                                  role=field(data, "role", "", 200) or None)}
            if name == "message":
                return {"message": store.post_message(field(data, "project_id", size=180), "user",
                                                      field(data, "text"),
                                                      task_id=field(data, "task_id", "", 180) or None)}
            task_id = field(data, "task_id", size=180)
            if name == "assign-role":
                return {"task": store.assign_role(task_id, field(data, "role_id", "", 180) or None,
                                                   expected_version=data.get("version"))}
            if name == "priority":
                return {"task": store.set_priority(task_id, data.get("priority"),
                                                    expected_version=data.get("version"))}
            if name == "dependency":
                store.add_dependency(task_id, field(data, "depends_on", size=180))
                return {"ok": True}
            if name == "revise":
                return {"task": store.revise(task_id, field(data, "instruction"))}
            if name == "verify":
                store.verify(task_id, {"evidence": field(data, "evidence")},
                             expected_revision=data.get("revision"))
                return {"ok": True}
            if name == "reconcile-stopped":
                if task_id in self.active:
                    raise ValueError("The local worker is still attached.")
                attempt_id = field(data, "attempt_id", size=180)
                if store.get_attempt(attempt_id)["task_id"] != task_id:
                    raise ValueError("Attempt does not belong to this task.")
                attempt = store.reconcile_stopped(attempt_id, outcome=field(data, "outcome", size=20),
                                                  evidence=field(data, "evidence"),
                                                  effects_known=data.get("effects_known"))
                return {"attempt": attempt}
            if name == "reconcile":
                evid = field(data, "evidence")
                action_id = field(data, "action_id", size=180)
                outcome = field(data, "outcome", size=20)
                return {"action": store.reconcile_action(task_id, action_id, outcome, evid)}
            if name == "control":
                return self._control(store, task_id, field(data, "action", size=20))
            if name == "run":
                return self._launch(store, task_id, data)
        raise KeyError("Unknown Hybrid action.")

    def _control(self, store, task_id, action):
        running = self.active.get(task_id)
        if action == "cancel":
            live_ids = set(store.cancel(task_id))
            for target, (stop, _) in self.active.items():
                current = store.get_task(target)
                if current["active_attempt"] in live_ids:
                    stop.set()
        elif action in {"pause", "resume"}:
            if running:
                raise ValueError("This runtime has no verified in-turn pause. Cancel or wait for a checkpoint.")
            store.set_status(task_id, "paused" if action == "pause" else "queued")
        else:
            raise ValueError("Unknown control action.")
        return {"ok": True}

    def _launch(self, store, task_id, data):
        from freehand.hybrid.policy import PolicyLedger, configured_options, configured_request

        runtime = field(data, "runtime", "claude", 20)
        runtime = "agy" if runtime == "antigravity" else runtime
        if runtime not in RUNTIMES and runtime != "auto":
            raise ValueError("Unknown runtime.")
        if data.get("fast") not in (None, False):
            raise ValueError("Fast is disabled under the subscription-only policy.")
        task = store.get_task(task_id)
        workdir = self._workdir(data)
        instruction = field(data, "instruction", task.get("instruction") or task["title"])
        configs = self._config().get("runtimes", {})
        model = field(data, "model", "", 180)
        effort = field(data, "effort", "", 32)
        if model and not IDENT.fullmatch(model):
            raise ValueError("Invalid model ID.")
        attempt_id = _request_id(data)
        fingerprint = hashlib.sha256(json.dumps(
            [task_id, runtime, model, effort, str(workdir), instruction, data.get("resume"), task["revision"]],
            ensure_ascii=False).encode("utf-8")).hexdigest()
        try:
            existing = store.get_attempt(attempt_id)
        except KeyError:
            existing = None
        if existing:
            if existing["task_id"] != task_id:
                raise ValueError("Request ID already belongs to another task.")
            journal = store.timeline_tail(task["project_id"], task_id=task_id, limit=100, important_only=True)
            if not any(event.get("attempt_id") == attempt_id and event["payload"].get("request_hash") == fingerprint
                       for event in journal):
                raise ValueError("Request changed or its receipt cannot be verified. Check the task before retrying.")
            return {"attempt": existing, "status": task["status"], "replayed": True}
        if task_id in self.active:
            raise ValueError("This task already has an active attempt.")
        ledger = PolicyLedger(self.database.with_name("policy.sqlite3"))
        reserved = False
        try:
            selection = configs if runtime == "auto" else {runtime: configs.get(runtime)}
            routes = configured_options(ledger, selection)
            if runtime != "auto" and not model:
                configured = configs.get(runtime) or {}
                model = configured.get("model") or RUNTIMES[runtime][1]
            if runtime != "auto" and not model:
                ledger.close()
                return self._wait(store, task_id, "Select a locally verified model.")
            if runtime != "auto" and routes and not any(r.model == model for r in routes):
                raise ValueError("Model is not in this runtime's verified local capabilities.")
            if runtime != "auto" and effort and routes and not any(r.model == model and effort in r.efforts
                                                                   for r in routes):
                raise ValueError("Effort is not in this model's verified local capabilities.")
            # A manually named route may be unranked. Automatic routing never treats unknown quality as adequate.
            request = configured_request(routes, configs, runtime=None if runtime == "auto" else runtime,
                                         model=model or None, effort=effort or None, fast=False,
                                         min_quality=1 if runtime == "auto" else 0)
            decision = ledger.reserve(attempt_id, routes, request)
            if decision.status != "ready" or decision.route is None:
                response = self._wait(store, task_id, decision.reason, decision.reset_at)
                ledger.close()
                return response
            reserved = True
            route = decision.route
            runtime, model = route.runtime, route.model
            resume_id, instruction = self._context(store, task, data, route, workdir, instruction)
            attempt = store.start_attempt(task_id, runtime, model=model, account=route.account, attempt_id=attempt_id,
                                          session_id=resume_id)
            store.apply_event(attempt_id, uuid.uuid4().hex, "decision", {
                "text": "Plan: run on a verified subscription, store the output, then verify the result.",
                "runtime": runtime, "model": model, "effort": effort, "fast": False, "reason": decision.reason,
                "workspace": str(workdir.relative_to(self.root)), "resumed": bool(resume_id), "request_hash": fingerprint,
            })
        except Exception:
            if reserved:
                ledger.release(attempt_id, consumed=False)
            ledger.close()
            raise
        stop = threading.Event()
        thread = threading.Thread(target=self._run, daemon=True,
                                  args=(task_id, attempt_id, runtime, model, effort, workdir, instruction, stop, ledger,
                                        (route.provider, route.account, route.pool, task["project_id"]), resume_id,
                                        "bot" if data.get("activity") == "bot" else "worker"))
        self.active[task_id] = (stop, thread)
        thread.start()
        return {"attempt": attempt, "status": "running"}

    def _context(self, store, task, data, route, workdir, instruction):
        task_id = task["id"]
        if data.get("resume") is True:
            attempts = store.attempts(task_id)
            candidate = attempts[-1] if attempts else None
            if not candidate or candidate["runtime"] != route.runtime or candidate["account"] != route.account \
                    or candidate["model"] != route.model or not candidate["session_id"]:
                raise ValueError("No matching prior session for this task. Start a new phase with a handoff.")
            prior = store.timeline_tail(task["project_id"], task_id=task_id, limit=500, important_only=True)
            if not any(event.get("attempt_id") == candidate["id"] and event.get("kind") == "decision"
                       and event.get("payload", {}).get("workspace") == str(workdir.relative_to(self.root))
                       for event in prior):
                raise ValueError("The prior session workspace could not be verified. Start a new phase.")
            return candidate["session_id"], instruction
        checkpoint = store.latest_checkpoint(task_id)
        if checkpoint and checkpoint.get("revision") == task["revision"]:
            text = json.dumps(checkpoint.get("state", {}), ensure_ascii=False)
            if len(text) <= 12000:
                instruction += "\n\nPrior task checkpoint (verify references; do not blindly repeat actions):\n" + text
        return None, instruction

    @staticmethod
    def _wait(store, task_id, reason, reset_at=None):
        store.set_status(task_id, "quota_limited")
        return {"status": "quota_limited", "reason": reason, "reset_at": reset_at}

    def _run(self, task_id, attempt_id, runtime, model, effort, workdir, instruction, cancel, ledger, usage_scope,
             resume_id, activity):
        provider, account, pool, project = usage_scope
        consumed = False
        seen_terminal = False
        cli_version = ""
        open_tools: set[str] = set()
        terminal = {"finished", "error", "cancelled", "blocked"}
        translation = {"completed": "finished", "failed": "error", "settings": "decision"}
        try:
            if runtime == "native":
                events = _native_stream(instruction, cwd=workdir, model=model, effort=effort,
                                        cancel=cancel, resume_id=resume_id)
            else:
                from freehand.hybrid.runtime import run_external
                events = run_external(runtime, instruction, cwd=workdir, model=model, effort=effort or None,
                                      fast=False, account_verified=True, overages_disabled=True,
                                      cancel=cancel, resume_id=resume_id)
            with Store(self.database) as store:
                for seq, event in enumerate(events, 1):
                    kind = translation.get(event.get("kind"), event.get("kind"))
                    if kind == "started":
                        consumed = True
                        cli_version = str(event.get("version") or event.get("cli_version") or "")
                    if kind not in terminal | {"started", "session", "output", "tool", "usage", "artifact", "decision"}:
                        continue
                    payload = {key: value for key, value in event.items() if key in {
                        "text", "reason", "session_id", "state", "path", "cumulative", "scope", "status",
                        "error", "model", "requested_model", "effective_model", "effective_effort", "permission_mode",
                        "tool_id", "name", "step", "code",
                    }}
                    if isinstance(payload.get("text"), str):
                        payload["text"] = payload["text"][:16000]
                    if kind == "session" and not payload.get("session_id"):
                        continue
                    if kind == "tool":
                        tool_key = str(event.get("tool_id") or event.get("step") or "unkeyed")
                        if event.get("state") in {"tool_end", "done", "completed"}:
                            open_tools.discard(tool_key)
                        else:
                            open_tools.add(tool_key)
                    if kind == "usage":
                        raw = event.get("raw") if isinstance(event.get("raw"), dict) else event.get("usage")
                        if isinstance(raw, dict):
                            # Native result summaries include an API price equivalent; only token counters enter here.
                            payload["usage"] = {k: v for k, v in raw.items() if k.endswith("_tokens")}
                            canonical = dict(event, raw=raw, turn=event.get("turn", seq))
                            ledger.record_result(attempt=attempt_id, event=canonical, provider=provider,
                                                 runtime=runtime, model=model, account=account, pool=pool,
                                                 project=project, source_version=cli_version,
                                                 new_process=not resume_id, activity=activity)
                    if kind == "blocked":
                        payload["status"] = "quota_limited" if event.get("code") == "quota" else "waiting_user"
                    if kind in {"error", "cancelled", "blocked"} and open_tools:
                        self._unknown_action(store, attempt_id)
                    outcome = store.apply_event(attempt_id, f"stream-{seq}", kind, payload, seq=seq)
                    if kind in terminal:
                        seen_terminal = True
                        if kind == "finished":
                            state = {"revision": store.get_attempt(attempt_id)["revision"],
                                     "output_excerpt": str(payload.get("text") or "")[:6000],
                                     "review": "Runtime completed; acceptance pending.",
                                     "session": store.get_attempt(attempt_id)["session_id"]}
                            store.checkpoint(attempt_id, state, cursor=outcome["cursor"],
                                             expected_revision=state["revision"])
                        break
                if not seen_terminal:
                    if open_tools:
                        self._unknown_action(store, attempt_id)
                    store.apply_event(attempt_id, uuid.uuid4().hex, "error", {"reason": "No terminal runtime event."})
        except Exception:
            if not seen_terminal:
                with Store(self.database) as store:
                    if open_tools:
                        self._unknown_action(store, attempt_id)
                    store.apply_event(attempt_id, uuid.uuid4().hex, "error", {
                        "reason": "The runtime stopped unexpectedly. Verify any external action before retrying.",
                    })
        finally:
            try:
                ledger.release(attempt_id, consumed=consumed)
            finally:
                ledger.close()
                with self.lock:
                    self.active.pop(task_id, None)

    @staticmethod
    def _unknown_action(store, attempt_id):
        store.apply_event(attempt_id, "unconfirmed-tool", "action_unknown", {
            "action_id": "unconfirmed-" + attempt_id,
            "reason": "Lost contact with a running tool; verify its actual effect before retrying.",
        })
