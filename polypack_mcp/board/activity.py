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
    for key in ("command", "CommandLine", "file_path", "path", "Path", "url", "query", "pattern", "code"):
        if isinstance(args.get(key), str):
            return f"{name}: {args[key]}"
    return name


def failure(error) -> list[str]:
    if isinstance(error, dict):
        error = error.get("message") or (error.get("data") or {}).get("message")
    return [f"failed: {error}"] if error else []


def render_line(line: str) -> list[str]:
    try:
        event = json.loads(line)
    except ValueError:
        return [line]
    if not isinstance(event, dict):
        return [line]
    if "event" in event:
        return render_agy(event)
    kind = event.get("type")
    if kind == "assistant":  # Claude Code and amp stream-json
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
            return failure(item.get("error")) if done else ["> " + item.get("tool", "tool")]
        return []
    if isinstance(event.get("part"), dict):  # opencode run --format json
        part = event["part"]
        if kind == "text":
            return [part.get("text", "")]
        if kind == "tool_use":
            state = part.get("state") or {}
            return ["> " + describe_tool(part.get("tool", "tool"), state.get("input") or {})] + failure(state.get("error"))
        return []
    data = event.get("data")
    if isinstance(data, dict):  # copilot --output-format json
        if kind == "assistant.message":
            return [data.get("content", "")]
        if kind == "tool.execution_start":
            return ["> " + describe_tool(data.get("toolName", "tool"), data.get("arguments") or {})]
        if kind == "tool.execution_complete" and data.get("success") is False:
            return failure(data.get("error"))
        return []
    if kind == "tool_use":  # hermes --format stream-json
        return ["> " + describe_tool(event.get("name", "tool"), event.get("input") or {})]
    if kind == "tool_result":
        return [f"failed: {event.get('name', 'tool')}"] if event.get("is_error") else []
    if kind == "text":
        return [event.get("text", "")]
    if kind == "result":
        return [f"finished: {event.get('subtype', '')}"]
    if kind == "error":
        return failure(event.get("error") or event.get("message"))
    return [] if kind else [line]


def render_agy(event: dict) -> list[str]:
    if event["event"] == "result":
        result = event.get("result") or {}
        return [result.get("response", ""), f"finished: {result.get('status', '')}"]
    step = event.get("step_update") or {}
    if step.get("step_type") != "tool" or step.get("state") != "ACTIVE":
        return []
    info = step.get("tool_info") or {}
    args = info.get("parameters") or {}
    name = args.get("ToolName") or step.get("tool_name", "tool")
    return ["> " + describe_tool(name, args.get("Arguments") or args)]


def join_chunks(raw: list[str]) -> list[str]:
    """Hermes streams its reply as many small text events; put each run of them back together."""
    out: list[str] = []
    chunks: list[str] = []

    def flush() -> None:
        if chunks:
            out.append(json.dumps({"type": "text", "text": "".join(chunks)}))
            chunks.clear()

    for line in raw:
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if isinstance(event, dict) and event.get("type") == "text" and isinstance(event.get("text"), str):
            chunks.append(event["text"])
        else:
            flush()
            out.append(line)
    flush()
    return out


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
    for raw in join_chunks(data.splitlines()):
        for text in render_line(raw):
            lines += [part[:300] for part in clean(text).splitlines() if part.strip()]
    return lines[-limit:]
