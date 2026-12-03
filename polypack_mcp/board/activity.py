"""Turn a background agent's output log into short, safe lines for the board."""

from __future__ import annotations

import json
import re
from pathlib import Path

TAIL_BYTES = 200_000


def clean(text: str) -> str:
    """Drop terminal escapes and other control characters from agent output."""
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


def describe_tool(name: str, args: dict) -> str:
    for key in ("command", "file_path", "path", "url", "query", "pattern"):
        if isinstance(args.get(key), str):
            return f"{name}: {args[key]}"
    return name


def render_line(line: str) -> list[str]:
    try:
        event = json.loads(line)
    except ValueError:
        return [line]
    if not isinstance(event, dict):
        return [line]
    kind = event.get("type")
    if kind == "assistant":  # Claude Code stream-json
        out = []
        for part in event.get("message", {}).get("content", []):
            if part.get("type") == "text":
                out.append(part.get("text", ""))
            elif part.get("type") == "tool_use":
                out.append("> " + describe_tool(part.get("name", "tool"), part.get("input") or {}))
        return out
    if kind in ("item.started", "item.completed"):  # codex exec --json
        item = event.get("item") or {}
        done = kind == "item.completed"
        if item.get("type") == "agent_message" and done:
            return [item.get("text", "")]
        if item.get("type") == "command_execution" and not done:
            return ["> " + item.get("command", "")]
        if item.get("type") == "mcp_tool_call":
            if not done:
                return ["> " + item.get("tool", "tool")]
            error = (item.get("error") or {}).get("message")
            return [f"failed: {error}"] if error else []
        return []
    if kind == "result":
        return [f"finished: {event.get('subtype', '')}"]
    return []


def log_path(state_dir: Path, task_id: str) -> Path:
    if not re.fullmatch(r"[\w-]+", task_id):
        raise ValueError("invalid task id")
    return state_dir / "logs" / f"{task_id}.log"


def tail(state_dir: Path, task_id: str, limit: int = 12) -> list[str]:
    try:
        with open(log_path(state_dir, task_id), "rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - TAIL_BYTES))
            data = handle.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return []
    lines = []
    for raw in data.splitlines():
        for text in render_line(raw):
            lines += [part[:300] for part in clean(text).splitlines() if part.strip()]
    return lines[-limit:]
