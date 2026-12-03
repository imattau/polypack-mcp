"""Claude Code PermissionRequest hook: ask the human with a desktop notification.

Anything other than an explicit click on "Allow once" denies the request.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from .activity import clean

ANSWER_SECONDS = 570          # Claude gives a hook 600 seconds
MAX_SHOWN = 300
MAX_LINES = 6


def full_text(request: dict) -> str:
    args = request.get("tool_input") or {}
    if set(args) <= {"command", "description", "timeout"} and isinstance(args.get("command"), str):
        body = args["command"]
    else:
        body = json.dumps(args, indent=2)
    # Escape rather than drop hidden characters: the human must see everything.
    body = "".join(c if c.isprintable() or c == "\n" else repr(c)[1:-1] for c in body)
    return f"{request.get('tool_name', 'tool')}\n{body}"


def fits(text: str) -> bool:
    return len(text) <= MAX_SHOWN and text.count("\n") <= MAX_LINES


def markup(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def notify(title: str, body: str, actions: dict[str, str], seconds: float) -> str:
    # Sent as a bare notify-send critical alert, with no app name: Omarchy lets those through Do Not
    # Disturb, and an unseen request would only run out and be denied.
    argv = ["notify-send", "--urgency=critical"]
    argv += [f"--action={key}={label}" for key, label in actions.items()]
    done = subprocess.run(argv + ["--", f"Polypack Board: {title}", markup(body)], capture_output=True, text=True, timeout=seconds)
    return done.stdout.strip()


def view(path: Path) -> None:
    subprocess.Popen(["xdg-terminal-exec", "--app-id=org.omarchy.agent", "-e", "less", "--", str(path)],
                     start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


def ask(request: dict, title: str, state_dir: Path, ask_user=notify, show=view,
        seconds: float = ANSWER_SECONDS) -> bool:
    text = full_text(request)
    deadline = time.monotonic() + seconds
    if fits(text):
        return ask_user(title, text, {"allow": "Allow once", "deny": "Deny"}, seconds) == "allow"
    # Too long to read in a notification: no Allow button until it has been opened.
    short = text[:MAX_SHOWN].rsplit("\n", MAX_LINES)[0] + "\n[truncated]"
    if ask_user(title, short, {"view": "View all", "deny": "Deny"}, seconds) != "view":
        return False
    path = state_dir / "requests" / f"{os.getpid()}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.chmod(0o600)
    try:  # the request may hold secrets: it is on disk only until the human has answered
        path.write_text(text + "\n")
        show(path)
        left = max(1.0, deadline - time.monotonic())
        return ask_user(title, "Allow the request you just viewed?", {"allow": "Allow once", "deny": "Deny"},
                        left) == "allow"
    finally:
        path.unlink(missing_ok=True)


def decision(allowed: bool) -> dict:
    body = {"behavior": "allow"} if allowed else {
        "behavior": "deny",
        "message": "The human did not allow this. Do not work around it; if the task needs it, mark it blocked."}
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": body}}


def summary(request: dict, allowed: bool) -> str:
    """For the task's thread, which every agent reads: the tool's name only, never what it was asked to do."""
    tool = clean(str(request.get("tool_name") or "tool")).replace("\n", " ")
    return f"[permission] {'allowed' if allowed else 'denied'}: {tool[:80]}"
