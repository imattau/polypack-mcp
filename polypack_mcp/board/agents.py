"""Discover the coding agents Omarchy manages and add them to the board.

"Adding" an agent connects it to the polypack MCP server and lists it in the
dispatcher config. Nothing here happens without a human asking for it, and no
launch command skips an agent's own permission checks.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import routing

SERVER_NAME = "polypack"
# Applies to dispatched runs only: permission prompts become desktop notifications.
CLAUDE_HOOKS = json.dumps({"hooks": {"PermissionRequest": [{"matcher": "*", "hooks": [
    {"type": "command", "command": "polypack-board permission-hook", "timeout": 600}]}]}})

# Some agents cannot ask in background mode, so dispatched runs pre-approve just what the board needs:
# reading tasks, updating them, adding linked replies, linking memories and using skills. Nothing that deletes.
SKILL_TOOLS = ("skill_find", "skill_get", "skill_propose", "skill_comment")  # proposals wait for the human
BOARD_TOOLS = ("memory_recall", "memory_get", "graph_query", "memory_update", "memory_store_with_link", "memory_link",
               "memory_batch", *SKILL_TOOLS)  # memory_batch only reads
CODEX_LAUNCH = ["codex", "exec", "--json", "--sandbox", "workspace-write", "--skip-git-repo-check"]
for _tool in BOARD_TOOLS:
    CODEX_LAUNCH += ["-c", f'mcp_servers.{SERVER_NAME}.tools.{_tool}.approval_mode="approve"']
CODEX_LAUNCH += ["--", "{prompt}"]
# Both for this run only; the user's own settings files are not changed.
AGY_SETTINGS = json.dumps({"permissions": {"allow": [f"mcp({SERVER_NAME}/{t})" for t in BOARD_TOOLS]}})
COPILOT_ALLOW = [f"--allow-tool={SERVER_NAME}({t})" for t in BOARD_TOOLS]

# Every agent gets the same room: read, edit and run commands inside the task's folder.
# Claude and Codex have their own sandboxes; Antigravity and OpenCode are wrapped in ours.
# Hermes does its work in its own gateway service, out of reach of either.
CLAUDE_SETTINGS = json.dumps({**json.loads(CLAUDE_HOOKS), "sandbox": {
    "enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False}})
CLAUDE_ALLOW = ",".join(f"mcp__{SERVER_NAME}__{t}" for t in BOARD_TOOLS)
# Commands are allowed for agy because the sandbox around it is what limits them.
AGY_WORK_SETTINGS = json.dumps({"permissions": {"allow": ["command(*)", *json.loads(AGY_SETTINGS)["permissions"]["allow"]]}})


def _confined(agent: str, *argv: str) -> list[str]:
    return ["polypack-board", "confine", agent, "--", *argv]


@dataclass(frozen=True)
class Support:
    launch: list[str]              # runs without a window; output goes to the task's activity log
    connect: list[str]             # argv that registers the MCP server; {url} is replaced
    config: str                    # the agent's config file, relative to HOME
    marker: str                    # regex that matches once the server is registered
    unguarded: bool = False        # the agent has no permission prompts at all


SUPPORTED = {
    "claude": Support(["claude", "-p", "--permission-mode", "acceptEdits", "--output-format", "stream-json",
                       "--verbose", "--settings", CLAUDE_SETTINGS, "--allowedTools", CLAUDE_ALLOW, "--", "{prompt}"],
                      ["claude", "mcp", "add", "--scope", "user", "--transport", "http", SERVER_NAME, "{url}"],
                      ".claude.json", rf'"{SERVER_NAME}"\s*:\s*\{{'),
    "codex": Support(CODEX_LAUNCH,
                     ["codex", "mcp", "add", SERVER_NAME, "--url", "{url}"],
                     ".codex/config.toml", rf'(?m)^\[mcp_servers\.{SERVER_NAME}\]'),
    "opencode": Support(_confined("opencode", "opencode", "run", "--standalone", "--format", "json", "--", "{prompt}"),
                        ["opencode", "mcp", "add", "--global", "--url", "{url}", SERVER_NAME],
                        ".config/opencode/opencode.json", rf'"{SERVER_NAME}"\s*:\s*\{{'),
    "agy": Support(_confined("agy", "agy", "--mode", "accept-edits", "--settings", AGY_WORK_SETTINGS,
                             "--output-format", "stream-json", "--print={prompt}"),
                   ["agy", "mcp", "add", SERVER_NAME, "{url}"],
                   ".gemini/config/mcp_config.json", rf'"{SERVER_NAME}"\s*:\s*\{{'),
    "amp": Support(["amp", "--stream-json", "--execute={prompt}"],
                   ["amp", "mcp", "add", SERVER_NAME, "{url}"],
                   ".config/amp/settings.json", rf'"{SERVER_NAME}"\s*:\s*\{{'),
    "copilot": Support(["copilot", *COPILOT_ALLOW, "--no-ask-user", "--output-format", "json", "--prompt={prompt}"],
                       ["copilot", "mcp", "add", "--transport", "http", SERVER_NAME, "{url}"],
                       ".copilot/mcp-config.json", rf'"{SERVER_NAME}"\s*:\s*\{{'),
    "hermes": Support(["env", "-u", "HERMES_SESSION_SOURCE", "hermes", "chat", "-Q", "--format", "stream-json",
                       "--query={prompt}"],
                      ["hermes", "config", "set", f"mcp_servers.{SERVER_NAME}.url", "{url}"],
                      ".hermes/config.yaml", rf'(?m)^mcp_servers:[ \t]*\n(?:(?:[ \t#].*)?\n)*?[ \t]+{SERVER_NAME}:'),
    "pi": Support(["pi", "--mode", "json", "--print", "--", "{prompt}"],
                  ["pi", "mcp", "add", SERVER_NAME, "--url", "{url}"],
                  ".pi/agent/mcp.json", rf'"{SERVER_NAME}"\s*:\s*\{{', unguarded=True),
    "openclaw": Support(["openclaw", "agent", "--agent", "main", "--message={prompt}"],
                        ["openclaw", "mcp", "add", SERVER_NAME, "--url", "{url}", "--transport", "streamable-http",
                         "--no-probe"],
                        ".openclaw/openclaw.json", rf'"{SERVER_NAME}"\s*:\s*\{{', unguarded=True),
}

# Commands earlier releases saved to the dispatcher config. One still saved unchanged is upgraded when
# loaded; anything edited by hand is left alone.
_TERMINAL = ["xdg-terminal-exec", "--app-id=org.omarchy.agent", "-e"]


def _without(argv: list[str], *tools: str) -> list[str]:
    """A saved command as it was before these tools were pre-approved."""
    def names(part: str) -> bool:
        return any(f".{tool}." in part or f"({tool})" in part for tool in tools)
    return [part for i, part in enumerate(argv)
            if not names(part) and not (part == "-c" and names(argv[i + 1]))]


def _agy_allow(tools, *more: str) -> str:
    return json.dumps({"permissions": {"allow": [*more, *(f"mcp({SERVER_NAME}/{t})" for t in tools)]}})


_BEFORE_SKILLS = tuple(t for t in BOARD_TOOLS if t not in SKILL_TOOLS)
_BEFORE_BATCH_AGY = _agy_allow(t for t in _BEFORE_SKILLS if t != "memory_batch")
_COPILOT_BEFORE_SKILLS = [p for p in COPILOT_ALLOW if not any(f"({t})" in p for t in SKILL_TOOLS)]


def _swap(agent: str, old: str, new: str) -> list[str]:
    return [new if part == old else part for part in SUPPORTED[agent].launch]


PREVIOUS = {
    "claude": [["claude", "-p", "--permission-mode", "auto", "--output-format", "stream-json", "--verbose",
                "--settings", CLAUDE_HOOKS, "--", "{prompt}"],
               _swap("claude", CLAUDE_ALLOW, ",".join(f"mcp__{SERVER_NAME}__{t}" for t in _BEFORE_SKILLS))],
    "codex": [_without(CODEX_LAUNCH, *SKILL_TOOLS), _without(CODEX_LAUNCH, *SKILL_TOOLS, "memory_batch"),
              _without(CODEX_LAUNCH, *SKILL_TOOLS, "memory_batch", "memory_link")],
    "opencode": [_TERMINAL + ["opencode", "--prompt={prompt}"],
                 ["opencode", "run", "--standalone", "--format", "json", "--", "{prompt}"]],
    "agy": [_TERMINAL + ["agy", "--prompt-interactive={prompt}"],
            ["agy", "--settings", _BEFORE_BATCH_AGY, "--output-format", "stream-json", "--print={prompt}"],
            ["agy", "--settings", _agy_allow(_BEFORE_SKILLS), "--output-format", "stream-json", "--print={prompt}"],
            _swap("agy", AGY_WORK_SETTINGS, _agy_allow(_BEFORE_SKILLS, "command(*)"))],
    "amp": [_TERMINAL + ["bash", "-c", 'printf "%s\\n" "$1" | exec amp', "amp", "{prompt}"]],
    "copilot": [_TERMINAL + ["copilot", "--interactive={prompt}"],
                ["copilot", *[p for p in _COPILOT_BEFORE_SKILLS if "memory_batch" not in p], "--no-ask-user",
                 "--output-format", "json", "--prompt={prompt}"],
                ["copilot", *_COPILOT_BEFORE_SKILLS, "--no-ask-user", "--output-format", "json", "--prompt={prompt}"]],
    "hermes": [_TERMINAL + ["env", "-u", "HERMES_SESSION_SOURCE", "hermes", "chat", "--tui", "--query={prompt}"]],
    "pi": [_TERMINAL + ["pi", "--", "{prompt}"]],
    "openclaw": [_TERMINAL + ["omarchy-launch-openclaw", "--tui", "--message", "{prompt}"]],
}
FALLBACK = {"claude": ("Claude Code", "claude"), "codex": ("Codex", "codex"),
            "opencode": ("OpenCode", "opencode"), "agy": ("Antigravity", "antigravity-cli")}


def parse_catalog(script: str) -> dict[str, tuple[str, str]]:
    """Read `name -> (label, mise tool)` from the omarchy-default-agent script."""
    found = {}
    for block in script.split(";;"):
        agent = re.search(r'\bagent="([\w.-]+)"', block)
        label = re.search(r'\bname="([^"]+)"', block)
        if not (agent and label):
            continue
        tool = re.search(r'\bagent_tool="([^"$]+)"', block) or re.search(r'\bagent_package="([^"$\[]+)', block)
        found[agent.group(1)] = (label.group(1), tool.group(1) if tool else agent.group(1))
    return found


def catalog() -> dict[str, tuple[str, str]]:
    script = shutil.which("omarchy-default-agent")
    found = parse_catalog(Path(script).read_text()) if script else {}
    return found or dict(FALLBACK)


def _mise_wrapper(path: Path) -> bool:
    """True for the stubs that install a tool the first time they run."""
    if "/mise/" in str(path):
        return True
    if path.is_symlink():
        return False
    try:
        return re.search(rb"mise (use|x) ", path.read_bytes()[:4096]) is not None
    except OSError:
        return False


def is_installed(name: str, tool: str) -> bool:
    found = shutil.which(name)
    if found and not _mise_wrapper(Path(found)):
        return True
    local = Path.home() / ".local/bin" / name
    if local.exists() and not _mise_wrapper(local):
        return True
    mise = shutil.which("mise")
    if not mise:
        return False
    return subprocess.run([mise, "where", tool], capture_output=True).returncode == 0


def is_connected(name: str) -> bool:
    support = SUPPORTED.get(name)
    if support is None:
        return False
    path = Path.home() / support.config
    if support.config.startswith(".config/") and os.environ.get("XDG_CONFIG_HOME"):
        path = Path(os.environ["XDG_CONFIG_HOME"]) / support.config.removeprefix(".config/")
    try:
        return re.search(support.marker, path.read_text()) is not None
    except OSError:
        return False


def config_dir() -> Path:
    return Path(os.environ.get("POLYPACK_BOARD_CONFIG", "~/.config/polypack-board/dispatcher.json")).expanduser().parent


def config_path() -> Path:
    return Path(os.environ.get("POLYPACK_BOARD_CONFIG", "~/.config/polypack-board/dispatcher.json")).expanduser()


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n")
    temp.replace(path)


RECORD_IDS = {"cursor-agent": "cursor"}  # usage records named differently from the agent


def in_omarchy_panel(name: str) -> bool:
    """The Omarchy Agents panel's own rule for showing an agent: it has usage, limits, a balance or a plan.

    True when there are no usage records at all, so a system without the panel hides nothing.
    """
    directory = routing.usage_dir()
    if not directory.is_dir() or not any(directory.glob("*.json")):
        return True
    try:
        record = json.loads((directory / f"{RECORD_IDS.get(name, name)}.json").read_text())
        counts = ("totalPrompts", "totalSessions", "activeDays", "todayPrompts", "todaySessions")
        return bool(any((record.get(k) or 0) > 0 for k in counts) or record.get("limits") or record.get("accounts")
                    or record.get("balance") is not None or (record.get("ready") is True and record.get("tierLabel")))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def discover(installed=is_installed) -> list[dict]:
    enabled = _read(config_path(), {}).get("agents", {})
    ignored = set(_read(config_dir() / "ignored-agents.json", []))
    rows = []
    for name, (label, tool) in sorted(catalog().items()):
        here = installed(name, tool)
        if not here and name not in enabled:
            continue
        row = {"name": name, "label": label, "installed": here, "supported": name in SUPPORTED,
               "connected": is_connected(name), "enabled": name in enabled, "ignored": name in ignored,
               "unguarded": name in SUPPORTED and SUPPORTED[name].unguarded}
        reported = in_omarchy_panel(name)
        # What the settings screen shows; an enabled agent stays so that it can be removed.
        row["listed"] = row["enabled"] or (here and row["supported"] and reported)
        row["offer"] = (here and row["supported"] and reported and not row["unguarded"]
                        and not row["enabled"] and not row["ignored"])
        rows.append(row)
    return rows


def add(name: str, url: str, run=subprocess.run, installed=is_installed, allow_unguarded: bool = False) -> None:
    support = SUPPORTED.get(name)
    if support is None:
        raise ValueError(f"{name} is not supported yet; supported: {', '.join(SUPPORTED)}")
    if not installed(name, catalog().get(name, FALLBACK.get(name, (name, name)))[1]):
        raise ValueError(f"{name} is not installed")
    if support.unguarded and not allow_unguarded:
        raise ValueError(f"{name} has no permission prompts, so dispatched tasks would run commands without asking. "
                         f"To accept that: polypack-board agents add {name} --no-permission-prompts")
    path = config_path()
    config = _read(path, {"projects": {"default": {"cwd": "~/Work/board"}}, "track_exit": True})
    if not is_connected(name):
        argv = [part.replace("{url}", url) for part in support.connect]
        done = run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
        if done.returncode != 0:
            raise ValueError(f"could not connect {name}: {(done.stderr or done.stdout).strip()[-300:]}")
    for project in config.get("projects", {}).values():
        if project.get("cwd"):
            Path(project["cwd"]).expanduser().mkdir(parents=True, exist_ok=True)
    config.setdefault("agents", {})[name] = launch_argv(name)
    _write(path, config)
    ignore(name, False)


def launch_argv(name: str) -> list[str]:
    return list(SUPPORTED[name].launch)


def upgrade(saved: dict[str, list[str]]) -> dict[str, list[str]]:
    return {name: launch_argv(name) if argv in PREVIOUS.get(name, []) else argv for name, argv in saved.items()}


def remove(name: str) -> None:
    """Stop dispatching to an agent. Its MCP connection is left alone."""
    config = _read(config_path(), {})
    agents = config.get("agents", {})
    if name not in agents:
        raise ValueError(f"{name} is not enabled")
    if len(agents) == 1:
        raise ValueError(f"{name} is the only agent; use `polypack-board kill` to stop launching")
    del agents[name]
    _write(config_path(), config)
    ignore(name, True)


def ignore(name: str, value: bool = True) -> None:
    path = config_dir() / "ignored-agents.json"
    names = set(_read(path, []))
    if value == (name in names):
        return
    _write(path, sorted(names ^ {name}))


def new_offers(state_dir: Path, rows: list[dict]) -> list[dict]:
    """Offers not announced before; records them so each is announced once."""
    path = state_dir / "announced-agents.json"
    seen = set(_read(path, []))
    fresh = [r for r in rows if r["offer"] and r["name"] not in seen]
    if fresh:
        _write(path, sorted(seen | {r["name"] for r in fresh}))
    return fresh
