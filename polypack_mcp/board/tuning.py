"""Model and effort for board runs, per agent. Unset means the agent's own configuration decides.

The choice is added to the launch command when a task is started, so the saved command, which later
releases upgrade, and the agent's own settings files stay as they are.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

# No leading dash and no spaces, so a value can never read as another option.
MODEL = re.compile(r"[A-Za-z0-9][\w.:/#@-]{0,99}")
LEVELS = ("low", "medium", "high", "xhigh", "max")
EFFORTS = {"claude": LEVELS, "codex": (*LEVELS, "ultra"), "agy": LEVELS,
           "hermes": ("none", "minimal", *LEVELS, "ultra"),
           "opencode": ()}  # OpenCode takes it as part of the model: provider/model#variant
SUPPORTED = tuple(EFFORTS)
KEYS = ("model", "effort")


def check(agent: str, key: str, value: str) -> None:
    if agent not in SUPPORTED:
        raise ValueError(f"the model and effort of {agent} cannot be set from here")
    if key == "model" and not MODEL.fullmatch(value):
        raise ValueError("a model name has no spaces and does not start with '-'")
    if key == "effort" and value not in EFFORTS[agent]:
        raise ValueError(f"effort for {agent} must be one of: {', '.join(EFFORTS[agent])}"
                         if EFFORTS[agent] else f"{agent} has no effort setting; add #variant to the model")


def _own_choice(argv: list[str], key: str) -> bool:
    """True if a hand-edited command already chooses this itself."""
    if key == "model":
        return any(part in ("--model", "-m") or part.startswith("--model=") for part in argv)
    return any(part in ("--effort", "--reasoning") or part.startswith(("--effort=", "model_reasoning_effort="))
               for part in argv)


def apply(agent: str, argv: list[str], chosen: dict) -> list[str]:
    """The launch command with this agent's chosen model and effort. Unchanged where nothing is chosen,
    a value is not acceptable, or the command is not shaped as expected."""
    values = {}
    for key in KEYS:
        value = chosen.get(key) if isinstance(chosen, dict) else None
        if isinstance(value, str) and value and not _own_choice(argv, key):
            try:
                check(agent, key, value)
            except ValueError:
                continue
            values[key] = value
    if not values:
        return argv
    model, effort = values.get("model"), values.get("effort")
    if agent in ("claude", "codex"):
        if "claude" not in argv and "codex" not in argv or "--" not in argv:
            return argv
        at = len(argv) - 1 - argv[::-1].index("--")
        if agent == "claude":
            extra = (["--model", model] if model else []) + (["--effort", effort] if effort else [])
        else:
            extra = (["-m", model] if model else []) + (["-c", f'model_reasoning_effort="{effort}"'] if effort else [])
    else:
        after = {"opencode": ["opencode", "run"], "agy": ["agy"], "hermes": ["hermes", "chat"]}[agent]
        # The last match: a wrapper such as `polypack-board confine agy --` names the agent too.
        found = [i for i in range(len(argv)) if argv[i:i + len(after)] == after]
        if not found:
            return argv
        at = found[-1] + len(after)
        extra = ["--model", model] if model else []
        if effort:
            extra += ["--reasoning" if agent == "hermes" else "--effort", effort]
    return argv[:at] + extra + argv[at:]


def models(agent: str, run=subprocess.run, home: Path | None = None) -> list[str]:
    """Model names the agent says it offers, where it can be asked; else an empty list."""
    try:
        if agent == "claude":
            return ["fable", "opus", "sonnet", "haiku"]
        if agent == "codex":
            data = json.loads(((home or Path.home()) / ".codex/models_cache.json").read_text())
            found = [m["slug"] for m in data["models"]]
        elif agent in ("agy", "opencode"):
            done = run([agent, "models"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
            found = [line.split()[0] for line in done.stdout.splitlines()
                     if line.strip() and not line.rstrip().endswith("...")] if done.returncode == 0 else []
        else:
            return []
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return []
    return [name for name in found if MODEL.fullmatch(name)]
