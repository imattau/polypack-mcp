"""Settings a human can change from the board instead of editing files or running commands."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

from . import agents, tuning

SETUP_UNIT = "polypack-semantic-setup"
HELPER = "http://127.0.0.1:8766/health"
DEFAULT_STORE = "~/.local/share/polypack-mcp"
LIMITS = {"max_concurrent": (1, 8), "max_launches_per_hour": (1, 60)}
DEFAULTS = {"routing": "pace", "max_concurrent": 2, "max_launches_per_hour": 6, "launch_limit": True,
            "librarian_hours": 0,
            "planning": False, "briefing": True}


def _systemctl(run, *args: str) -> str:
    return run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=30).stdout.strip()


def _healthy() -> str | None:
    try:
        with urllib.request.urlopen(HELPER, timeout=3) as response:
            return json.loads(response.read()).get("model", "unknown model")
    except (OSError, ValueError):
        return None


def semantic_status(run=subprocess.run, healthy=_healthy) -> dict:
    try:
        setup = _systemctl(run, "is-active", f"{SETUP_UNIT}.service")
        if setup in ("active", "activating"):
            return {"state": "installing", "detail": "downloading and setting up; this takes several minutes"}
        wired = "POLYPACK_MCP_EMBEDDING_URL" in _systemctl(run, "show", "polypack-mcp.service", "-p", "Environment")
        if wired and (model := healthy()):
            return {"state": "on", "detail": model}
        if setup == "failed":
            return {"state": "failed", "detail": f"setup failed; see: journalctl --user -u {SETUP_UNIT}"}
        if wired:
            return {"state": "failed", "detail": "the embedding helper is not answering"}
        return {"state": "off", "detail": "recall uses word overlap and recent activity"}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"state": "unknown", "detail": str(exc)}


def store_path(run=subprocess.run) -> str:
    found = re.search(r"--store[ =]([^\s;]+)", _systemctl(run, "show", "polypack-mcp.service", "-p", "ExecStart"))
    return found.group(1) if found else str(Path(DEFAULT_STORE).expanduser())


def _size(path: str) -> int:
    try:
        return os.lstat(path).st_size
    except OSError:
        return 0


def storage(directory: str) -> dict:
    """What the memory store takes on disk, in bytes. The embedding model is counted apart."""
    sizes = {"snapshot": 0, "history": 0, "other": 0, "model": 0}
    for root, _, files in os.walk(directory):
        parts = Path(root).relative_to(directory).parts
        for name in files:
            kind = ("model" if ".embedding" in parts else "snapshot" if name.startswith("snapshot")
                    else "history" if name.startswith(("mutations", "wal")) else "other")
            sizes[kind] += _size(os.path.join(root, name))
    return {**sizes, "path": directory}


def set_semantic(on: bool, run=subprocess.run) -> None:
    server = shutil.which("polypack-mcp") or str(Path.home() / ".local/bin/polypack-mcp")
    command = [server, "embeddings", "setup" if on else "disable", *(["qwen3"] if on else []),
               "--store", store_path(run)]
    if on:
        if semantic_status(run)["state"] == "installing":
            raise ValueError("semantic search is already being set up")
        _systemctl(run, "reset-failed", f"{SETUP_UNIT}.service")
        command = ["systemd-run", "--user", f"--unit={SETUP_UNIT}", f"--working-directory={Path.home()}",
                   "--setenv=PIP_RESUME_RETRIES=20", "--setenv=PIP_DEFAULT_TIMEOUT=120", *command]
    done = run(command, capture_output=True, text=True, timeout=120, cwd=str(Path.home()))
    if done.returncode != 0:
        raise ValueError((done.stderr or done.stdout).strip()[-300:] or "command failed")


def _config() -> dict:
    data = agents._read(agents.config_path(), None)
    if data is None:
        raise ValueError("no dispatcher config yet; add an agent first")
    return data


def show(run=subprocess.run) -> dict:
    data = agents._read(agents.config_path(), {})
    try:
        disk = storage(store_path(run))
    except (OSError, subprocess.TimeoutExpired):
        disk = None
    chosen = data.get("tuning", {})
    tunable = [{"name": name, "model": chosen.get(name, {}).get("model", ""),
                "effort": chosen.get(name, {}).get("effort", ""), "efforts": list(tuning.EFFORTS[name])}
               for name in data.get("agents", {}) if name in tuning.SUPPORTED]
    return {"tuning": tunable, "storage": disk, "dispatcher": {k: data.get(k, v) for k, v in DEFAULTS.items()},
            "configured": bool(data), "semantic": semantic_status(run), "agents": agents.discover()}


def change(key: str, value: str, run=subprocess.run, has_key: bool = True) -> None:
    if key in ("semantic", "librarian", "planning", "launch_limit", "briefing") and value not in ("on", "off"):
        raise ValueError(f"{key} must be on or off")
    if key == "semantic":
        set_semantic(value == "on", run)
        return
    data = _config()
    if key.startswith(("model.", "effort.")):
        what, _, agent = key.partition(".")
        chosen = data.setdefault("tuning", {}).setdefault(agent, {})
        if value in ("", "default"):
            chosen.pop(what, None)
        else:
            tuning.check(agent, what, value)
            chosen[what] = value
        if not chosen:
            del data["tuning"][agent]
    elif key == "routing":
        if value not in ("pace", "rotate"):
            raise ValueError("routing must be pace or rotate")
        data[key] = value
    elif key in LIMITS:
        low, high = LIMITS[key]
        if not (value.isdigit() and low <= int(value) <= high):
            raise ValueError(f"{key} must be between {low} and {high}")
        data[key] = int(value)
    elif key in ("planning", "launch_limit", "briefing"):
        data[key] = value == "on"
    elif key == "librarian":
        if value == "on" and not has_key:
            raise ValueError("the librarian needs your signing key; run `polypack-board init-key`")
        data["librarian_hours"] = 24 if value == "on" else 0
        codex = data.get("agents", {}).get("codex")
        # A saved Codex command from an older release lacks the approval to link memories.
        if value == "on" and codex and any(".approval_mode=" in part for part in codex):
            data["agents"]["codex"] = agents.launch_argv("codex")
    else:
        raise ValueError(f"unknown setting {key}")
    agents._write(agents.config_path(), data)
