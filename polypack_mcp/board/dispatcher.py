"""polypack-dispatch: launches agents for approved open tasks, within hard limits.

Safety defaults: only projects listed in the config are served, only
human-approved tasks are launched, concurrency and hourly launches are capped,
and `polypack-board kill` stops everything. Agent output never reaches a shell:
the launch command is an argv list and the prompt is a single argument.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from . import activity, agents, signing
from .caller import DEFAULT_URL, BoardError, ConflictError, McpCaller, is_connection_failure, unwrap_error
from .cli import KILL_FILE
from .core import CANCELLED, CLAIMED, OPEN, PAUSED, Board, board_context
from .protocol import PROTOCOL

STATE_DIR = Path(os.environ.get("POLYPACK_BOARD_STATE", "~/.local/state/polypack-board")).expanduser()
CONFIG_PATH = Path(os.environ.get("POLYPACK_BOARD_CONFIG", "~/.config/polypack-board/dispatcher.json")).expanduser()
DEFAULT_COMMAND = ["omarchy", "agent", "prompt", "{prompt}"]


@dataclass
class Config:
    url: str = DEFAULT_URL
    projects: dict[str, dict[str, Any]] = field(default_factory=dict)  # allow-list: name -> {"cwd": ...}
    agents: dict[str, list[str]] = field(default_factory=lambda: {"default": DEFAULT_COMMAND})
    max_concurrent: int = 2
    max_launches_per_hour: int = 6
    lease_seconds: int = 900
    max_attempts: int = 3
    poll_seconds: int = 10
    steer_grace_seconds: int = 120
    allow_unapproved: bool = False
    track_exit: bool = False  # True only if the launch command stays alive while the agent works

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        data = json.loads(Path(path).expanduser().read_text())
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        cfg = cls(**known)
        if not cfg.projects:
            raise SystemExit("config has no projects: the dispatcher serves only allow-listed projects")
        return cfg


class Handle(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...


Launcher = Callable[..., Handle]


class _Group:
    """A background agent and everything it started."""

    def __init__(self, process: subprocess.Popen) -> None:
        self.process = process

    def poll(self) -> int | None:
        return self.process.poll()

    def terminate(self) -> None:
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def is_windowed(argv: list[str]) -> bool:
    return Path(argv[0]).name == "xdg-terminal-exec"


def subprocess_launcher(argv: list[str], cwd: str | None, env: dict[str, str] | None = None,
                        log: Path | None = None) -> Handle:
    out: Any = subprocess.DEVNULL
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        out = open(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")
    try:
        process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=out if log is None else subprocess.STDOUT, start_new_session=True,
                                   env={**os.environ, **(env or {})})
    finally:
        if log is not None:
            out.close()
    return process if is_windowed(argv) else _Group(process)


def build_prompt(context: str, task: dict, owner: str, steers: list[dict]) -> str:
    lines = [PROTOCOL.format(context=context), "",
             f"You are `{owner}`. The dispatcher has already claimed this task for you "
             f"(lease {task['metadata'].get('lease_until')}); refresh it, do not re-claim.",
             f"Task id: {task['id']}", f"Task: {task['content']}",
             "Read the task thread first (graph_query neighbors, then memory_get each linked memory) for prior handoffs."]
    if steers:
        lines.append("Human steers waiting for you (acknowledge each):")
        lines += [f"- {s['id']}: {s['content']}" for s in steers]
    return "\n".join(lines)


@dataclass
class Running:
    handle: Handle
    project: str
    task_id: str
    owner: str
    started: float
    background: bool = False


class Dispatcher:
    def __init__(self, config: Config, caller: Any, key: bytes | None, launcher: Launcher = subprocess_launcher,
                 kill_file: Path = KILL_FILE, state_dir: Path = STATE_DIR) -> None:
        self.config, self.caller, self.key, self.launcher = config, caller, key, launcher
        self.kill_file, self.state_dir = kill_file, Path(state_dir)
        self.running: dict[str, Running] = {}
        self.rotation = 0
        self.delivered: set[str] = set()  # steers already put in a prompt; never restart twice for one
        self.log_path = self.state_dir / "dispatcher.log"
        self.launch_path = self.state_dir / "launches.json"

    def log(self, event: str, **fields: Any) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a") as fh:
            fh.write(json.dumps({"ts": time.time(), "event": event, **fields}) + "\n")

    def _launches(self, now: float) -> list[float]:
        try:
            stamps = json.loads(self.launch_path.read_text())
        except (OSError, ValueError):
            stamps = []
        return [t for t in stamps if now - t < 3600]

    def _record_launch(self, now: float) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.launch_path.write_text(json.dumps(self._launches(now) + [now]))

    def _board(self, project: str) -> Board:
        ctx = self.config.projects[project].get("context") or board_context(project)
        return Board(self.caller, ctx, self.key)

    def stop_all(self, reason: str) -> None:
        for r in self.running.values():
            r.handle.terminate()
            self.log("terminated", task=r.task_id, reason=reason)
        self.running.clear()

    def pick_agent(self, task: dict) -> str:
        hint = task["metadata"].get("agent")
        if hint in self.config.agents:
            return hint
        names = [n for n in self.config.agents if n != "default"] or ["default"]
        self.rotation += 1
        return names[(self.rotation - 1) % len(names)]

    async def cycle(self, now: float | None = None) -> dict[str, int]:
        now = time.time() if now is None else now
        stats = {"launched": 0, "terminated": 0, "expired": 0}
        if self.kill_file.exists():
            if self.running:
                stats["terminated"] = len(self.running)
            self.stop_all("kill switch")
            return stats

        boards = {p: self._board(p) for p in self.config.projects}
        # 1. reconcile processes we started against the board
        for task_id, run in list(self.running.items()):
            board = boards[run.project]
            waiting = self.state_dir / "waiting" / task_id
            if waiting.exists() and run.handle.poll() is None:  # a human is being asked: keep the claim
                try:
                    await board.heartbeat(task_id, run.owner, self.config.lease_seconds, now)
                except (ConflictError, BoardError):
                    pass
            task = await board.get_task(task_id)
            status = task["metadata"].get("status")
            # A background agent's exit always counts; a window may hand off and return at once.
            exited = (self.config.track_exit or run.background) and run.handle.poll() is not None
            if status in (PAUSED, CANCELLED):
                run.handle.terminate(); stats["terminated"] += 1
                self.log("terminated", task=task_id, reason=status); del self.running[task_id]
            elif status != CLAIMED or task["metadata"].get("owner") != run.owner:
                del self.running[task_id]  # finished, handed off or reassigned
            elif exited:
                await board.expire_leases(now, self.config.max_attempts, force=frozenset({task_id}))
                self.log("agent_exited_early", task=task_id); del self.running[task_id]
            else:
                late = [s for s in await board.pending_steers(task_id)
                        if s["verified"] and s["id"] not in self.delivered
                        and now - s["createdAt"] > self.config.steer_grace_seconds]
                if late:  # agent isn't reading steers: restart it with the steer in its prompt
                    run.handle.terminate(); stats["terminated"] += 1
                    await board.release_for_steer(task_id)
                    self.log("restarted_for_steer", task=task_id, steers=[s["id"] for s in late]); del self.running[task_id]

        # 2. housekeeping
        for project, board in boards.items():
            stats["expired"] += len(await board.expire_leases(now, self.config.max_attempts))

        # 3. launch within budget
        claimed = 0
        for b in boards.values():
            claimed += len(await b.list_tasks(CLAIMED))
        slots = self.config.max_concurrent - claimed
        budget = self.config.max_launches_per_hour - len(self._launches(now))
        for project, board in boards.items():
            for task in await board.list_tasks(OPEN):
                if slots <= 0 or budget <= 0:
                    return stats
                if not (self.config.allow_unapproved or board.is_approved(task)):
                    continue
                agent = self.pick_agent(task)
                owner = f"dispatch:{agent}"
                try:
                    task = await board.claim(task["id"], owner, self.config.lease_seconds, now)
                except (ConflictError, BoardError):
                    continue
                template = self.config.agents[agent]
                steers = [s for s in await board.pending_steers(task["id"]) if s["verified"]]
                self.delivered.update(s["id"] for s in steers)
                prompt = build_prompt(board.context, task, owner, steers)
                argv = [part.replace("{prompt}", prompt) for part in template]
                cwd = os.path.expanduser(self.config.projects[project].get("cwd", "")) or None
                try:
                    env = {"POLYPACK_BOARD_TASK": task["id"], "POLYPACK_BOARD_PROJECT": project,
                           "POLYPACK_BOARD_AGENT": agent, "POLYPACK_BOARD_URL": self.config.url}
                    log = None if is_windowed(argv) else activity.log_path(self.state_dir, task["id"])
                    (self.state_dir / "waiting" / task["id"]).unlink(missing_ok=True)
                    handle = self.launcher(argv, cwd, env, log)
                except OSError as exc:
                    await board.expire_leases(now, self.config.max_attempts, force=frozenset({task["id"]}))
                    self.log("launch_failed", task=task["id"], agent=agent, error=str(exc))
                    continue
                self.running[task["id"]] = Running(handle, project, task["id"], owner, now, not is_windowed(argv))
                self._record_launch(now)
                slots -= 1; budget -= 1; stats["launched"] += 1
                self.log("launched", task=task["id"], agent=agent, project=project)
        return stats


def reload_config(config: Config, path: Path, seen: float) -> tuple[Config, float]:
    """Pick up edits (such as an added agent) without a restart; keep the old config if broken."""
    try:
        mtime = path.stat().st_mtime
        if mtime == seen:
            return config, seen
        return Config.load(path), mtime
    except (OSError, ValueError, TypeError, SystemExit) as exc:
        print(f"config not reloaded: {exc}", file=sys.stderr, flush=True)
        return config, seen


def announce_agents(state_dir: Path = STATE_DIR) -> None:
    """Tell the human once about each newly installed agent they could add."""
    try:
        for row in agents.new_offers(state_dir, agents.discover()):
            subprocess.run(["notify-send", "--app-name=Polypack Board", f"{row['label']} can join the board",
                            f"Open the Polypack Board and type /add {row['name']}"], timeout=10)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"agent check failed: {exc}", file=sys.stderr, flush=True)


async def serve(config: Config, once: bool = False, path: Path | None = None) -> None:
    key = signing.load_key()
    if key is None and not config.allow_unapproved:
        raise SystemExit("no human signing key; run `polypack-board init-key` (or set allow_unapproved)")
    dispatcher: Dispatcher | None = None
    seen, checked = 0.0, 0.0
    while True:
        try:
            async with McpCaller(config.url).open() as caller:
                if dispatcher is None:
                    dispatcher = Dispatcher(config, caller, key)
                dispatcher.caller = caller
                while True:
                    if path is not None:
                        config, seen = reload_config(config, path, seen)
                        dispatcher.config = config
                    if not once and time.monotonic() - checked >= 60:
                        checked = time.monotonic()
                        await asyncio.to_thread(announce_agents)
                    try:
                        stats = await dispatcher.cycle()
                        if any(stats.values()):
                            print(json.dumps(stats), flush=True)
                    except BoardError as exc:
                        print(f"cycle error: {exc}", file=sys.stderr, flush=True)
                    if once:
                        return
                    await asyncio.sleep(config.poll_seconds)
        except BaseException as exc:  # server down or connection dropped: keep agents, retry
            if not is_connection_failure(exc):
                raise
            err = unwrap_error(exc)
            print(f"connection error: {type(err).__name__}: {err}", file=sys.stderr, flush=True)
            if once:
                raise SystemExit(2)
            await asyncio.sleep(max(config.poll_seconds, 5))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="polypack-dispatch", description="Launch agents for approved board tasks")
    p.add_argument("--config", default=str(CONFIG_PATH)); p.add_argument("--once", action="store_true")
    args = p.parse_args(argv)
    try:
        path = Path(args.config).expanduser()
        asyncio.run(serve(Config.load(path), args.once, path))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
