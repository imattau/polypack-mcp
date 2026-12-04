"""Run an agent that cannot confine itself inside a bubblewrap sandbox.

The whole system is readable but only the task's folder and the agent's own state can be
written. The agent's settings and code stay read-only, so a run cannot loosen them for the
next one; the desktop's session sockets and the human signing key are hidden. The network
stays open, because the agent needs it to reach its model. Antigravity keeps its sign-in in
the keyring, so it is given a filtered session bus that reaches the keyring and nothing else.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import signing

# Rewritten by the agent at every start. It gets an empty one, and what it writes there is dropped.
SCRATCH = {"agy": [".gemini/antigravity-cli/bin"]}
# Agents that need the keyring, and so a filtered bus, to sign in.
KEYRING = ("agy",)
# Per agent, relative to HOME: what it must write, and what inside that stays read-only.
STATE = {
    "opencode": ([".local/share/opencode", ".local/state/opencode", ".cache/opencode"], []),
    "agy": ([".gemini", ".cache/antigravity"],
            [".gemini/config", ".gemini/antigravity-cli/settings.json"]),
}


def command(agent: str, argv: list[str], cwd: Path, home: Path | None = None, key: Path | None = None,
            runtime: Path | None = None, bwrap: str | None = None, bus: Path | None = None) -> list[str]:
    """The bwrap command that runs `argv` for `agent` with only `cwd` and its state writable."""
    home = (home or Path.home()).resolve()
    key = key or signing.DEFAULT_KEY_PATH
    runtime = runtime or Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    bwrap = bwrap or shutil.which("bwrap")
    if agent not in STATE:
        raise ValueError(f"no sandbox is defined for {agent}")
    if not bwrap:
        raise ValueError(f"bubblewrap (bwrap) is not installed, so {agent} cannot be confined; not running it")
    cwd = cwd.resolve()
    writable, locked = STATE[agent]
    if cwd == home or cwd in home.parents or any((home / part).is_relative_to(cwd) for part in writable):
        raise ValueError(f"{cwd} is too wide to be a task folder; give the project its own directory")
    made = [bwrap, "--die-with-parent", "--unshare-pid", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp"]
    if runtime.is_dir():
        made += ["--tmpfs", str(runtime)]
    for part in writable:
        if (home / part).is_dir():
            made += ["--bind", str(home / part), str(home / part)]
    for part in SCRATCH.get(agent, []):
        if (home / part).is_dir():
            made += ["--tmpfs", str(home / part)]
    for part in locked:
        if (home / part).exists():
            made += ["--ro-bind", str(home / part), str(home / part)]
    made += ["--bind", str(cwd), str(cwd)]
    if key.is_file():
        made += ["--ro-bind", "/dev/null", str(key)]
    if bus:
        inside = runtime / "bus"
        made += ["--ro-bind", str(bus), str(inside), "--setenv", "DBUS_SESSION_BUS_ADDRESS", f"unix:path={inside}"]
    return [*made, "--chdir", str(cwd), "--", *argv]


def _keyring_bus() -> tuple[Path, int]:
    """A session bus that only reaches the keyring. It lasts until the returned descriptor closes."""
    proxy, address = shutil.which("xdg-dbus-proxy"), os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    if not proxy or not address:
        raise ValueError("xdg-dbus-proxy and a session bus are needed to reach the keyring; not running it")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    for old in Path(runtime or tempfile.gettempdir()).glob("polypack-bus-*"):
        try:  # only an empty one, left by a finished run, can be removed
            if time.time() - old.stat().st_mtime > 60:
                old.rmdir()
        except OSError:
            pass
    socket = Path(tempfile.mkdtemp(prefix="polypack-bus-", dir=runtime)) / "bus"
    ours, theirs = os.pipe()
    subprocess.Popen([proxy, f"--fd={theirs}", address, str(socket), "--filter",
                      "--talk=org.freedesktop.secrets"], pass_fds=(theirs,))
    os.close(theirs)
    if not os.read(ours, 1):
        raise ValueError("the keyring bus proxy did not start; not running the agent")
    os.set_inheritable(ours, True)
    return socket, ours


def run(agent: str, argv: list[str]) -> None:
    made = command(agent, argv, Path.cwd())
    if agent in KEYRING:
        bus, held = _keyring_bus()
        made = command(agent, argv, Path.cwd(), bus=bus)
        made[1:1] = ["--sync-fd", str(held)]
    os.execv(made[0], made)
