"""Choose an agent by how fast it is using its allowance.

Omarchy writes one usage record per agent. For each limit window the "pace" is
the share still unused minus the share of the window still to run: positive
means there is spare allowance that would otherwise lapse, negative means the
agent is burning faster than the window refills. An agent is judged by its
worst window.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

FULL = 0.90               # at or above this on any window, don't launch
MAX_AGE = 30 * 60         # older records are not trusted
REFRESH_AGE = 10 * 60
BUSY_PENALTY = 0.05       # per task already running; usage records lag behind launches


@dataclass(frozen=True)
class Usage:
    name: str
    state: str                    # "ok", "full" or "unknown"
    pace: float = 0.0
    detail: str = ""
    resets_at: float | None = None  # when a full agent frees up


def usage_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(base) / "omarchy/agents/usage"


def window_seconds(label: str) -> int | None:
    text = label.lower()
    hours = re.search(r"(\d+)\s*-?\s*h(our)?\b", text)
    if hours:
        return int(hours.group(1)) * 3600
    days = re.search(r"(\d+)\s*-?\s*d(ay)?\b", text)
    if days:
        return int(days.group(1)) * 86400
    if "week" in text:
        return 7 * 86400
    if "month" in text:
        return 30 * 86400
    return None


def timestamp(text: object) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def judge(name: str, record: object, now: float) -> Usage:
    def unknown(why: str) -> Usage:
        return Usage(name, "unknown", detail=why)

    if not isinstance(record, dict):
        return unknown("no usage record")
    # Omarchy's own words, when it has any, say why (signed out, no plan, ...).
    said = " ".join(str(record.get("usageStatusText") or record.get("authHelpText") or "").split())[:80]
    because = f" ({said})" if said else ""
    if not record.get("ready"):
        return unknown("usage not ready" + because)
    if record.get("limitsStale"):
        return unknown("usage limits are stale" + because)
    updated = timestamp(record.get("updatedAt"))
    if updated is None or now - updated > MAX_AGE:
        return unknown("usage record is old")
    windows, dated, full_until, full = [], False, [], []
    for limit in record.get("limits") or []:
        if not isinstance(limit, dict) or not isinstance(limit.get("percent"), (int, float)):
            continue
        label, used = str(limit.get("label", "")), float(limit["percent"])
        length, reset = window_seconds(label), timestamp(limit.get("resetsAt"))
        if reset is not None:
            dated = True
            if reset <= now:
                used, reset = 0.0, None   # the window has rolled over since the record was written
        if used >= FULL:
            full.append(f"{label} {used:.0%} used")
            if reset:
                full_until.append(reset)
            continue
        to_run = 1.0 if reset is None or length is None else min(1.0, (reset - now) / length)
        windows.append(((1 - used) - to_run, used, label))
    if full:
        return Usage(name, "full", detail=", ".join(full), resets_at=max(full_until) if full_until else None)
    if not windows:
        return unknown("no limits reported" + because)
    if not dated:  # all-zero limits with no reset times say nothing about what is left
        return unknown("limits have no reset times")
    pace, used, label = min(windows)
    return Usage(name, "ok", pace, f"{1 - used:.0%} left of {label}, pace {pace:+.2f}")


class Router:
    def __init__(self, directory: Path | None = None, runner=subprocess.run) -> None:
        self.directory, self.runner = directory or usage_dir(), runner
        self.turn = 0

    def read(self, name: str, now: float) -> Usage:
        try:
            record = json.loads((self.directory / f"{name}.json").read_text())
        except (OSError, ValueError):
            record = None
        return judge(name, record, now)

    def rank(self, names: list[str], now: float, busy: dict[str, int] | None = None,
             avoid: str | None = None) -> list[Usage]:
        """Agents that may be launched, best first. Measured agents beat unmeasured ones,
        which take turns. `avoid` (the agent that just failed this task) goes last."""
        busy = busy or {}
        usages = [self.read(n, now) for n in names]
        known = sorted((u for u in usages if u.state == "ok"),
                       key=lambda u: -(u.pace - BUSY_PENALTY * busy.get(u.name, 0)))
        rest = sorted((u for u in usages if u.state == "unknown"), key=lambda u: busy.get(u.name, 0))
        if rest and not known:
            shift = self.turn % len(rest)
            rest = rest[shift:] + rest[:shift]
        return sorted(known + rest, key=lambda u: u.name == avoid)

    def launched(self) -> None:
        self.turn += 1

    def refresh(self, names: list[str], now: float) -> None:
        """Ask Omarchy to update limits that are getting old."""
        omarchy = shutil.which("omarchy")
        old = []
        for name in names:
            try:
                record = json.loads((self.directory / f"{name}.json").read_text())
                updated = timestamp(record.get("updatedAt"))
            except (OSError, ValueError, AttributeError):
                updated = None
            if updated is None or now - updated > REFRESH_AGE:
                old.append(name)
        if omarchy and old:
            self.runner([omarchy, "agent", "usage", "update", "--limits-only", *old],
                        capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
