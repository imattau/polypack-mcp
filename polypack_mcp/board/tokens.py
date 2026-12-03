"""How many tokens a background run used, read from the agent's own output where it says."""

from __future__ import annotations

import json
from pathlib import Path


def _count(usage: dict, *names: str) -> int:
    return sum(int(usage.get(name) or 0) for name in names)


def _one(event: dict) -> tuple[bool, dict] | None:
    """(adds to earlier ones, {fresh, cached, output}) if this line reports usage."""
    kind = event.get("type") or event.get("event")
    if kind == "result" and isinstance(event.get("usage"), dict):          # Claude Code, Amp
        u = event["usage"]
        return False, {"fresh": _count(u, "input_tokens", "cache_creation_input_tokens"),
                       "cached": _count(u, "cache_read_input_tokens"), "output": _count(u, "output_tokens")}
    if kind == "turn.completed" and isinstance(event.get("usage"), dict):  # Codex: input includes cached
        u = event["usage"]
        cached = _count(u, "cached_input_tokens")
        return True, {"fresh": max(0, _count(u, "input_tokens") - cached), "cached": cached,
                      "output": _count(u, "output_tokens")}
    part = event.get("part")
    if kind == "step_finish" and isinstance(part, dict) and isinstance(part.get("tokens"), dict):  # OpenCode
        u, cache = part["tokens"], part["tokens"].get("cache") or {}
        return True, {"fresh": _count(u, "input") + _count(cache, "write"), "cached": _count(cache, "read"),
                      "output": _count(u, "output")}
    result = event.get("result")
    if kind == "result" and isinstance(result, dict) and isinstance(result.get("usage"), dict):   # Antigravity
        u = result["usage"]
        return False, {"fresh": _count(u, "input_tokens"), "cached": _count(u, "cache_read_tokens"),
                       "output": _count(u, "output_tokens")}
    if kind == "result" and isinstance(event.get("tokens"), dict):         # Hermes: input includes cached
        u = event["tokens"]
        cached = _count(u, "cache_read")
        return False, {"fresh": max(0, _count(u, "input") - cached), "cached": cached,
                       "output": _count(u, "output")}
    return None


def read(path: Path) -> dict | None:
    total: dict | None = None
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            found = _one(json.loads(line))
        except (ValueError, TypeError, AttributeError):
            continue
        if found:
            adds, usage = found
            total = {k: total[k] + v for k, v in usage.items()} if adds and total else usage
    return total


def summary(path: Path) -> list[dict]:
    """Average per run, by agent and by whether it was briefed."""
    groups: dict[tuple[str, bool], list[dict]] = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
            groups.setdefault((row["agent"], bool(row["briefing"])), []).append(row)
        except (ValueError, KeyError, TypeError):
            continue
    return [{"agent": agent, "briefed": briefed, "runs": len(rows),
             **{k: round(sum(r[k] for r in rows) / len(rows)) for k in ("fresh", "cached", "output")}}
            for (agent, briefed), rows in sorted(groups.items())]
