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
from urllib.parse import urlsplit

from . import activity, agents, briefing, librarian, permission, plans, routing, signing, skill, tokens, tuning
from .caller import DEFAULT_URL, BoardError, ConflictError, McpCaller, is_connection_failure, unwrap_error
from .cli import KILL_FILE
from .core import BLOCKED, CANCELLED, CLAIMED, OPEN, PAUSED, Board, board_context, DONE
from .protocol import PROTOCOL

STATE_DIR = Path(os.environ.get("POLYPACK_BOARD_STATE", "~/.local/state/polypack-board")).expanduser()
CONFIG_PATH = Path(os.environ.get("POLYPACK_BOARD_CONFIG", "~/.config/polypack-board/dispatcher.json")).expanduser()
# Earlier releases launched this when no agent had been added. It starts the default agent with its
# permission prompts switched off, so it is never run now, not even from a saved config.
UNSAFE_FALLBACK = ["omarchy", "agent", "prompt", "{prompt}"]


@dataclass
class Config:
    url: str = DEFAULT_URL
    projects: dict[str, dict[str, Any]] = field(default_factory=dict)  # allow-list: name -> {"cwd": ...}
    agents: dict[str, list[str]] = field(default_factory=dict)
    tuning: dict[str, dict[str, str]] = field(default_factory=dict)  # agent -> {"model": ..., "effort": ...}
    max_concurrent: int = 2
    max_launches_per_hour: int = 6
    launch_limit: bool = True  # False lifts the hourly cap; max_concurrent still applies
    lease_seconds: int = 900
    max_run_seconds: int = 3600  # a launched agent is stopped after this long
    max_attempts: int = 3
    poll_seconds: int = 10
    steer_grace_seconds: int = 120
    allow_unapproved: bool = False
    routing: str = "pace"  # or "rotate"
    track_exit: bool = False  # True only if the launch command stays alive while the agent works
    briefing: bool = True  # put the task's thread and related saved records in each launch prompt
    planning: bool = False  # split each new task into steps (approved by the human) shared out in turn
    librarian_hours: float = 0  # check the store this often and run a librarian task if needed; 0 is off

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        data = json.loads(Path(path).expanduser().read_text())
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        cfg = cls(**known)
        cfg.agents = agents.upgrade({k: v for k, v in cfg.agents.items() if v != UNSAFE_FALLBACK})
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


def build_prompt(context: str, task: dict, owner: str, steers: list[dict], brief: str = "") -> str:
    lines = [PROTOCOL.format(context=context), "",
             f"You are `{owner}`. The dispatcher has already claimed this task for you "
             f"(lease {task['metadata'].get('lease_until')}); refresh it, do not re-claim.",
             f"Task id: {task['id']}", f"Task: {task['content']}",
             "The briefing below has this task's recent thread; fetch more only if you need it." if brief else
             "Read the task thread first (graph_query neighbors, then memory_get each linked memory) for prior handoffs."]
    # Each shell command that needs approval interrupts the human; the board and memory need none.
    lines.append("Use the polypack MCP tools for the board and memory, not shell commands, and your file tools to "
                 "read and write files. Keep any shell command short and simple.")
    meta = task["metadata"]
    if meta.get("parent") and meta.get("after_all"):
        lines.append(f"This summarises the answers to task {meta['parent']}. Read the answer tasks listed below.")
    elif meta.get("parent") and not meta.get("step"):
        lines.append(f"This is your own answer to a question asked of several agents (task {meta['parent']}). Answer "
                     "independently: do not read that task's other sub-tasks, their threads or their results.")
    elif meta.get("parent"):
        lines.append(f"This is step {meta.get('step')} of {meta.get('steps')} of task {meta['parent']}. Read that task's "
                     "thread, and the results of earlier steps (its PART_OF neighbors), then do only your step.")
    if steers:
        lines.append("Human steers waiting for you (acknowledge each):")
        lines += [f"- {s['id']}: {s['content']}" for s in steers]
    if brief:
        lines += ["", brief]
    return "\n".join(lines)


def restrict(template: list[str]) -> list[str]:
    """Take destructive memory tools away from a librarian run, where the agent allows it."""
    if "claude" not in template or "--" not in template:
        return template
    at = template.index("--")
    tools = ",".join(f"mcp__{agents.SERVER_NAME}__{t}" for t in librarian.FORBIDDEN_TOOLS)
    return template[:at] + ["--disallowedTools", tools] + template[at:]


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
                 kill_file: Path = KILL_FILE, state_dir: Path = STATE_DIR,
                 router: routing.Router | None = None,
                 notify: Callable[[str, str], None] | None = None) -> None:
        self.notify = notify
        self.config, self.caller, self.key, self.launcher = config, caller, key, launcher
        self.kill_file, self.state_dir = kill_file, Path(state_dir)
        self.running: dict[str, Running] = {}
        self.router = router
        self.waiting_for_usage: set[str] = set()  # tasks already told that every agent is full
        self.rotation = 0
        self.measuring: dict[str, tuple[Handle, Path, dict]] = {}  # runs whose token use is still to be read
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

    def _alive(self, run: "Running") -> bool:
        """Known to be running: only when the launch command stays alive as long as the agent."""
        return (self.config.track_exit or run.background) and run.handle.poll() is None

    def stop_all(self, reason: str) -> None:
        for r in self.running.values():
            r.handle.terminate()
            self.log("terminated", task=r.task_id, reason=reason)
        self.running.clear()

    def eligible(self, task: dict) -> list[str]:
        names = [n for n in self.config.agents if n != "default"] or list(self.config.agents)
        if task["metadata"].get(librarian.NAME):  # runs unattended and unapproved: never an agent that cannot ask
            names = [n for n in names if not (n in agents.SUPPORTED and agents.SUPPORTED[n].unguarded)]
        return names

    def pick_agent(self, task: dict) -> str | None:
        names = self.eligible(task)
        hint = task["metadata"].get("agent")
        if hint in self.config.agents:
            return hint
        if not names:
            return None
        self.rotation += 1
        return names[(self.rotation - 1) % len(names)]

    def _nobody(self) -> str:
        if not self.config.agents:
            return "waiting: no agents have been added. Add one in Settings or with `polypack-board agents add <name>`."
        return "waiting: no enabled agent may run this task"

    def choose(self, task: dict, now: float) -> tuple[str | None, str]:
        """The agent for a task and why; None means wait."""
        hint = task["metadata"].get("agent")
        back = task["metadata"].get("return_to") if hint not in self.config.agents else None
        if self.router is None or self.config.routing != "pace":
            names = self.eligible(task)
            if back in names:
                return back, ""
            if task["metadata"].get("parent") and hint not in self.config.agents and names:
                return plans.turn_order(task, names)[0], ""
            agent = self.pick_agent(task)
            return agent, "" if agent else self._nobody()
        names = self.eligible(task)
        if not names:
            return None, self._nobody()
        turns = bool(task["metadata"].get("parent")) and hint not in self.config.agents
        if hint in self.config.agents:
            names = [hint]
        busy: dict[str, int] = {}
        for run in self.running.values():
            name = run.owner.removeprefix("dispatch:")
            busy[name] = busy.get(name, 0) + 1
        last = str(task["metadata"].get("last_owner") or "").removeprefix("dispatch:")
        ranked = self.router.rank(names, now, busy, avoid=last or None)
        if not ranked:
            full = [self.router.read(n, now) for n in names]
            resets = [u.resets_at for u in full if u.resets_at]
            when = f"; next reset {time.strftime('%a %H:%M', time.localtime(min(resets)))}" if resets else ""
            return None, "waiting: " + "; ".join(f"{u.name} {u.detail}" for u in full) + when
        best = ranked[0]
        if back in {u.name for u in ranked}:  # the human wrote to a stopped task: the agent that had it, if usable
            best = next(u for u in ranked if u.name == back)
            ranked = [best] + [u for u in ranked if u.name != back]
            turns = False
        if turns:  # a step of a split task: take turns, passing over agents that are out of usage
            usable = {u.name: u for u in ranked}
            best = next(usable[n] for n in plans.turn_order(task, names) if n in usable)
            ranked = [best] + [u for u in ranked if u.name != best.name]
        why = f"{best.name}: {'pinned, ' if hint == best.name else ''}{'its turn, ' if turns else ''}{best.detail}"
        others = [f"{u.name} {u.pace:+.2f}" if u.state == "ok" else f"{u.name} unmeasured: {u.detail}" for u in ranked[1:]]
        skipped = [f"{n} full: {self.router.read(n, now).detail}" for n in names if n not in {u.name for u in ranked}]
        if others or skipped:
            why += f" (others: {', '.join(others + skipped)})"
        return best.name, why

    async def _note(self, board: Board, task_id: str, text: str) -> None:
        """Say on the task's thread what the dispatcher did to it."""
        try:
            await board.reply(task_id, "dispatcher", text)
        except (ConflictError, BoardError) as exc:
            self.log("note_failed", task=task_id, error=str(exc))

    async def _announce(self, boards: dict[str, Board]) -> None:
        """Tell the human when a task becomes blocked, or one they wrote is finished."""
        path = self.state_dir / "statuses.json"
        try:
            seen = json.loads(path.read_text())
        except (OSError, ValueError):
            seen = None  # first run: remember how things are, announce nothing old
        now_seen = dict(seen or {})  # archived tasks are remembered, so restoring one is not news
        for board in boards.values():
            for task in await board.list_tasks():
                meta, status = task["metadata"], task["metadata"].get("status")
                now_seen[task["id"]] = status
                if seen is None or seen.get(task["id"]) == status or meta.get(librarian.NAME) or meta.get("draft"):
                    continue
                title = meta.get("title") or task["content"][7:150]
                if status == BLOCKED and not (meta.get("children") or meta.get("ask_all")):
                    planned = await plans.pending_plan(board, task["id"])
                    self.notify("A plan is waiting for your approval" if planned else "A task is blocked", title)
                elif status == DONE and meta.get("created_by") == "human" and not meta.get("parent"):
                    self.notify("Your task is finished", title)
        if now_seen != seen:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(now_seen))

    def _measure(self, task_id: str, ended: bool = False) -> None:
        """Note what a finished background run used, if its output says."""
        entry = self.measuring.get(task_id)
        if entry is None or not (ended or entry[0].poll() is not None):
            return
        handle, log, row = self.measuring.pop(task_id)
        if used := tokens.read(log):
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with open(self.state_dir / "tokens.jsonl", "a") as fh:
                fh.write(json.dumps({**row, **used}) + "\n")

    async def cycle(self, now: float | None = None) -> dict[str, int]:
        now = time.time() if now is None else now
        stats = {"launched": 0, "terminated": 0, "expired": 0}
        for task_id in list(self.measuring):
            self._measure(task_id)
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
                await self._note(board, task_id, f"{run.owner} exited without finishing the task.")
            elif self._alive(run) and now - run.started > self.config.max_run_seconds:
                run.handle.terminate(); stats["terminated"] += 1
                await board.expire_leases(now, self.config.max_attempts, force=frozenset({task_id}))
                self.log("ran_too_long", task=task_id); del self.running[task_id]
                await self._note(board, task_id,
                                 f"Stopped {run.owner}: it ran longer than {self.config.max_run_seconds // 60} minutes.")
            else:
                late = [s for s in await board.pending_steers(task_id)
                        if s["verified"] and s["id"] not in self.delivered
                        and now - s["createdAt"] > self.config.steer_grace_seconds]
                if late:  # agent isn't reading steers: restart it with the steer in its prompt
                    run.handle.terminate(); stats["terminated"] += 1
                    await board.release_for_steer(task_id)
                    self.log("restarted_for_steer", task=task_id, steers=[s["id"] for s in late]); del self.running[task_id]
                    await self._note(board, task_id, f"Restarting: {run.owner} had not acknowledged your message after "
                                                     f"{self.config.steer_grace_seconds} seconds.")
                elif self._alive(run) and task["metadata"].get("lease_until", now) - now < self.config.lease_seconds / 2:
                    try:  # the process is running: its claim must not lapse just because it forgot to renew it
                        await board.heartbeat(task_id, run.owner, self.config.lease_seconds, now)
                    except (ConflictError, BoardError):
                        pass

        # 2. housekeeping
        for project, board in boards.items():
            for task in await board.expire_leases(now, self.config.max_attempts):
                stats["expired"] += 1
                had = task["metadata"].get("last_owner")
                then = "blocked after too many attempts" if task["metadata"]["status"] == BLOCKED else "open again"
                await self._note(board, task["id"], f"The claim by {had} lapsed; the task is {then}.")
            for task_id in await plans.close_finished(board):
                self.log("split_task_finished", task=task_id)
        if self.notify:
            await self._announce(boards)
        if self.config.librarian_hours > 0 and self.key and boards:
            try:
                made = await librarian.run_if_due(next(iter(boards.values())), self.state_dir / "librarian.json",
                                                  now, self.config.librarian_hours * 3600, self.log)
                if made:
                    self.log("librarian_task", task=made["id"])
            except BoardError as exc:
                self.log("librarian_failed", error=str(exc))

        # 3. launch within budget
        claimed = 0
        for b in boards.values():
            claimed += len(await b.list_tasks(CLAIMED))
        slots = self.config.max_concurrent - claimed
        budget = (self.config.max_launches_per_hour - len(self._launches(now))
                  if self.config.launch_limit else float("inf"))
        for project, board in boards.items():
            everything = {t["id"]: t for t in await board.list_tasks()}
            own = self.config.projects[project].get("max_concurrent")  # a limit within the overall one
            free = float("inf") if own is None else own - sum(
                t["metadata"].get("status") == CLAIMED for t in everything.values())
            # Steps in order, whatever order they were listed in.
            for task in [t for t in everything.values() if t["metadata"].get("status") == OPEN]:
                if slots <= 0 or budget <= 0:
                    return stats
                if free <= 0:
                    break
                if not (self.config.allow_unapproved or board.is_approved(task)):
                    continue
                if task["metadata"].get("draft") or plans.waiting(task, everything):
                    continue
                agent, why = self.choose(task, now)
                if agent is None:
                    if task["id"] not in self.waiting_for_usage:
                        self.waiting_for_usage.add(task["id"])
                        self.log("waiting_for_usage", task=task["id"], reason=why)
                        await board.reply(task["id"], "dispatcher", f"[routing] {why}")
                    continue
                self.waiting_for_usage.discard(task["id"])
                owner = f"dispatch:{agent}"
                try:
                    task = await board.claim(task["id"], owner, self.config.lease_seconds, now)
                except (ConflictError, BoardError):
                    continue
                template = self.config.agents[agent]
                steers = [s for s in await board.pending_steers(task["id"]) if s["verified"]]
                self.delivered.update(s["id"] for s in steers)
                brief = ""
                if self.config.briefing and not task["metadata"].get(librarian.NAME):
                    try:
                        brief = await briefing.build(board, task)
                    except BoardError as exc:  # an agent can still work without one
                        self.log("briefing_failed", task=task["id"], error=str(exc))
                prompt = build_prompt(board.context, task, owner, steers, brief)
                if self.config.planning and plans.needs_plan(task):
                    prompt += "\n\n" + plans.INSTRUCTIONS.format(limit=plans.MAX_STEPS, task=task["id"],
                                                                 context=board.context, owner=owner)
                if task["metadata"].get(librarian.NAME):
                    template = restrict(template)
                # Before the prompt goes in, so nothing a task says can look like part of the command.
                template = tuning.apply(agent, template, self.config.tuning.get(agent, {}))
                argv = [part.replace("{prompt}", prompt) for part in template]
                cwd = os.path.expanduser(self.config.projects[project].get("cwd", "")) or None
                try:
                    env = {"POLYPACK_BOARD_TASK": task["id"], "POLYPACK_BOARD_PROJECT": project,
                           "POLYPACK_BOARD_AGENT": agent, "POLYPACK_BOARD_URL": self.config.url}
                    log = None if is_windowed(argv) else activity.log_path(self.state_dir, task["id"])
                    (self.state_dir / "waiting" / task["id"]).unlink(missing_ok=True)
                    self._measure(task["id"], ended=True)  # before its log is overwritten
                    handle = self.launcher(argv, cwd, env, log)
                except OSError as exc:
                    await board.expire_leases(now, self.config.max_attempts, force=frozenset({task["id"]}))
                    self.log("launch_failed", task=task["id"], agent=agent, error=str(exc))
                    continue
                self.running[task["id"]] = Running(handle, project, task["id"], owner, now, not is_windowed(argv))
                self._record_launch(now)
                if log is not None:
                    self.measuring[task["id"]] = (handle, log, {"ts": now, "task": task["id"], "agent": agent,
                                                                "briefing": len(brief)})
                slots -= 1; free -= 1; budget -= 1; stats["launched"] += 1
                self.log("launched", task=task["id"], agent=agent, project=project, reason=why)
                if why:
                    self.router.launched()
                    try:
                        await board.reply(task["id"], "dispatcher", f"[routing] {why}")
                    except (ConflictError, BoardError) as exc:
                        self.log("routing_note_failed", task=task["id"], error=str(exc))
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


def desktop_notice(title: str, body: str) -> None:
    try:
        subprocess.run(["notify-send", "--app-name=Polypack Board", "--", title, permission.markup(body[:150])], timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"notification failed: {exc}", file=sys.stderr, flush=True)


def announce_agents(state_dir: Path = STATE_DIR) -> None:
    """Tell the human once about each newly installed agent they could add."""
    try:
        for row in agents.new_offers(state_dir, agents.discover()):
            subprocess.run(["notify-send", "--app-name=Polypack Board", f"{row['label']} can join the board",
                            f"Open the Polypack Board and type /add {row['name']}"], timeout=10)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"agent check failed: {exc}", file=sys.stderr, flush=True)


async def wait_for_server(url: str, timeout: float = 60, interval: float = 0.5) -> bool:
    """Wait for the server to accept connections: at login or on restart the dispatcher can start first."""
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    deadline = time.monotonic() + timeout
    while True:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(parts.hostname, port), 5)
        except (OSError, asyncio.TimeoutError):
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(interval)
            continue
        writer.close()
        return True


async def serve(config: Config, once: bool = False, path: Path | None = None) -> None:
    key = signing.load_key()
    if key is None and not config.allow_unapproved:
        raise SystemExit("no human signing key; run `polypack-board init-key` (or set allow_unapproved)")
    dispatcher: Dispatcher | None = None
    seen, checked, refreshed = 0.0, 0.0, 0.0
    try:
        skill.refresh()  # a skill the human installed stays in step with these commands
    except OSError as exc:
        print(f"skill not refreshed: {exc}", file=sys.stderr, flush=True)
    if not await wait_for_server(config.url):
        print(f"polypack-mcp is not answering at {config.url}; will keep trying", file=sys.stderr, flush=True)
    while True:
        try:
            async with McpCaller(config.url).open() as caller:
                if dispatcher is None:
                    dispatcher = Dispatcher(config, caller, key, router=routing.Router(), notify=desktop_notice)
                dispatcher.caller = caller
                while True:
                    if path is not None:
                        config, seen = reload_config(config, path, seen)
                        dispatcher.config = config
                    if not once and time.monotonic() - checked >= 60:
                        checked = time.monotonic()
                        await asyncio.to_thread(announce_agents)
                    if config.routing == "pace" and time.monotonic() - refreshed >= 300:
                        refreshed = time.monotonic()
                        try:
                            await asyncio.to_thread(dispatcher.router.refresh, list(config.agents), time.time())
                        except (OSError, subprocess.TimeoutExpired) as exc:
                            print(f"usage refresh failed: {exc}", file=sys.stderr, flush=True)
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
