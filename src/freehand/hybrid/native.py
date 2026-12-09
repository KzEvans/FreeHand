"""Run the native engine with an explicitly pinned ChatGPT subscription route."""

from __future__ import annotations

import pathlib
import sys

from rich.console import Console

from freehand import session, ui
from freehand.runtime import providers


def main() -> int:
    if len(sys.argv) != 4:
        return 2
    cwd = pathlib.Path.cwd()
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
        import json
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
